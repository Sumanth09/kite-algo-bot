#!/usr/bin/env python3
"""
Kite Algo Bot -> OpenAlgo hosted strategy adapter.
Uses OpenAlgo's connected broker data feed (Upstox in this deployment).
PAPER-ONLY: deliberately contains no order-placement, modify, or cancel calls.
The strategy decision rules are a hosted adaptation of the repository's
ORB, VWAP pullback, index trend, gap-and-go, mean-reversion, ATR trend,
and liquidity/volume breakout concepts. It is not the original multi-module
Kite runtime; Kite-specific execution and WebSocket code are not imported.

OpenAlgo hosted-strategy environment:
  OPENALGO_API_KEY, OPENALGO_HOST, OPENALGO_STRATEGY_EXCHANGE
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import signal
import time
from datetime import datetime, timedelta, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from openalgo import api

IST = ZoneInfo("Asia/Kolkata")
API_KEY = os.getenv("OPENALGO_API_KEY", "").strip()
HOST = os.getenv("HOST_SERVER") or os.getenv("OPENALGO_HOST", "http://127.0.0.1:5000")
EXCHANGE = os.getenv("OPENALGO_STRATEGY_EXCHANGE", "NSE")
STRATEGY_NAME = os.getenv("STRATEGY_NAME", "Kite Algo Bot - OpenAlgo Upstox Paper")
SYMBOLS = [s.strip() for s in os.getenv(
    "KITEBOT_SYMBOLS",
    "RELIANCE,HDFCBANK,ICICIBANK,INFY,TCS,SBIN,AXISBANK,KOTAKBANK,LT,BHARTIARTL"
).split(",") if s.strip()]

STARTING_CAPITAL = float(os.getenv("PAPER_CAPITAL", "200000"))
RISK_PER_TRADE_PCT = float(os.getenv("RISK_PER_TRADE_PCT", "0.5"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "3.0"))
MAX_DRAWDOWN_PCT = float(os.getenv("MAX_DRAWDOWN_PCT", "6.0"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "4"))
MAX_CAPITAL_DEPLOYED_PCT = float(os.getenv("MAX_CAPITAL_DEPLOYED_PCT", "80"))
MIN_SCORE = float(os.getenv("MIN_SCORE_TO_TRADE", "65"))
MAX_HOLDING_BARS = int(os.getenv("MAX_HOLDING_BARS", "72"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))
SLIPPAGE_PCT = float(os.getenv("PAPER_SLIPPAGE_PCT", "0.03")) / 100.0
STATE_DIR = Path(os.getenv("STRATEGY_STATE_DIR", "data/kitebot_openalgo"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = STATE_DIR / "paper_state.json"
TRADES_FILE = STATE_DIR / "paper_trades.csv"

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s IST | %(levelname)s | %(message)s",
)
log = logging.getLogger("kitebot_openalgo")
STOP = False


def stop_handler(_sig, _frame):
    global STOP
    STOP = True


signal.signal(signal.SIGTERM, stop_handler)
signal.signal(signal.SIGINT, stop_handler)


def now_ist():
    return datetime.now(IST)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            log.exception("State file unreadable; starting a fresh paper ledger.")
    return {
        "cash": STARTING_CAPITAL,
        "equity_peak": STARTING_CAPITAL,
        "realized_pnl": 0.0,
        "day": now_ist().date().isoformat(),
        "day_start_equity": STARTING_CAPITAL,
        "positions": {},
        "last_bar": {},
    }


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str))
    tmp.replace(STATE_FILE)


def record_trade(row):
    exists = TRADES_FILE.exists()
    with TRADES_FILE.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "timestamp", "symbol", "side", "qty", "entry", "exit",
            "stop", "target", "pnl", "reason", "score", "strategy"
        ])
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rsi(s, n=14):
    d = s.diff()
    up = d.clip(lower=0).ewm(alpha=1/n, adjust=False).mean()
    down = (-d.clip(upper=0)).ewm(alpha=1/n, adjust=False).mean()
    return 100 - (100 / (1 + up / down.replace(0, float("nan"))))


def atr(df, n=14):
    pc = df.close.shift(1)
    tr = pd.concat([
        df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1/n, adjust=False).mean()


def vwap(df):
    typical = (df.high + df.low + df.close) / 3
    day = df.index.date
    pv = typical * df.volume
    vol = df.volume.replace(0, float("nan"))
    return (pv.groupby(day).cumsum() / vol.groupby(day).cumsum()).ffill()


def fetch_bars(client, symbol):
    end = now_ist().date()
    start = end - timedelta(days=12)
    frame = client.history(
        symbol=symbol, exchange=EXCHANGE, interval="5m",
        start_date=start.strftime("%Y-%m-%d"),
        end_date=end.strftime("%Y-%m-%d"),
    )
    if frame is None or len(frame) < 35:
        return None
    df = frame.copy()
    df.columns = [str(c).lower() for c in df.columns]
    needed = ["open", "high", "low", "close", "volume"]
    if not all(c in df.columns for c in needed):
        return None
    if not isinstance(df.index, pd.DatetimeIndex):
        for key in ("timestamp", "datetime", "date"):
            if key in df.columns:
                df.index = pd.to_datetime(df[key])
                break
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    if df.index.tz is None:
        df.index = df.index.tz_localize(IST)
    else:
        df.index = df.index.tz_convert(IST)
    df = df[needed].apply(pd.to_numeric, errors="coerce").dropna()
    return df.sort_index().loc[~df.sort_index().index.duplicated(keep="last")]


def evaluate(df):
    """Return the strongest long setup, with explainable component scores."""
    if df is None or len(df) < 35:
        return None
    d = df.copy()
    d["ema9"], d["ema20"], d["ema50"] = ema(d.close, 9), ema(d.close, 20), ema(d.close, 50)
    d["atr"] = atr(d)
    d["rsi2"] = rsi(d.close, 2)
    d["rvol"] = d.volume / d.volume.rolling(20).mean().replace(0, float("nan"))
    d["vwap"] = vwap(d)
    cur, prev = d.iloc[-1], d.iloc[-2]
    price = float(cur.close)
    a = float(cur.atr) if pd.notna(cur.atr) else 0
    if not a or price <= 0:
        return None

    candidates = []
    # 1) Opening range breakout with relative-volume confirmation.
    today = d[d.index.date == d.index[-1].date()]
    if len(today) >= 4:
        opening = today.iloc[:3]
        or_high = float(opening.high.max())
        if price > or_high and float(cur.rvol or 0) >= 1.5:
            candidates.append(("ORB", 68 + min(12, (float(cur.rvol)-1.5)*8), or_high, 2.0))

    # 2) VWAP pullback/reclaim in an established EMA trend.
    if price > float(cur.ema50) and price > float(cur.vwap) and float(prev.close) <= float(prev.vwap) and price >= float(cur.ema20):
        candidates.append(("VWAP_PULLBACK", 70, price - 1.2*a, 1.8))

    # 3) Gap-and-go: gap from prior close plus high RVOL and range break.
    if len(today) >= 4:
        prior_days = d[d.index.date < d.index[-1].date()]
        if len(prior_days):
            prior_close = float(prior_days.iloc[-1].close)
            day_open = float(today.iloc[0].open)
            gap = (day_open / prior_close - 1) * 100 if prior_close else 0
            if 1.0 <= gap <= 6.0 and price > float(today.iloc[:3].high.max()) and float(cur.rvol or 0) >= 2.0:
                candidates.append(("GAP_AND_GO", 72, day_open - a, 2.0))

    # 4) Mean reversion only above the 50 EMA (short RSI oversold rebound).
    if price > float(cur.ema50) and float(prev.rsi2 or 50) < 10 and float(cur.rsi2 or 0) > float(prev.rsi2 or 0):
        candidates.append(("MEAN_REVERSION", 66, price - 1.5*a, 1.5))

    # 5) ATR trend continuation / EMA pullback.
    if float(cur.ema20) > float(cur.ema50) and price > float(cur.ema20) and float(prev.close) <= float(prev.ema20):
        candidates.append(("ATR_TREND", 68, price - 2.0*a, 2.5))

    # 6) Breakout over the previous 20 bars on expanding volume.
    prior = d.iloc[-21:-1]
    if len(prior) == 20 and price > float(prior.high.max()) and float(cur.rvol or 0) >= 1.8:
        candidates.append(("VOLUME_BREAKOUT", 70 + min(10, (float(cur.rvol)-1.8)*5), price - 1.2*a, 2.0))

    # 7) Index-style EMA trend confirmation proxy for liquid equities.
    if float(cur.ema9) > float(cur.ema20) > float(cur.ema50) and float(prev.ema9) <= float(prev.ema20):
        candidates.append(("EMA_TREND_CROSS", 67, price - 1.5*a, 2.0))

    if not candidates:
        return None
    name, score, stop, rr = max(candidates, key=lambda x: x[1])
    risk = price - stop
    if risk <= 0:
        return None
    return {
        "strategy": name, "score": float(score), "entry": price,
        "stop": float(stop), "target": float(price + risk*rr),
        "bar_time": d.index[-1].isoformat(), "atr": a,
    }


def mark_to_market(state, prices):
    unrealized = 0.0
    invested = 0.0
    for symbol, pos in state["positions"].items():
        px = prices.get(symbol, pos["entry"])
        unrealized += (px - pos["entry"]) * pos["qty"]
        invested += pos["entry"] * pos["qty"]
    return state["cash"] + invested + unrealized, unrealized, invested


def close_position(state, symbol, price, reason, score=0, strategy=""):
    pos = state["positions"].pop(symbol)
    exit_price = price * (1 - SLIPPAGE_PCT)
    pnl = (exit_price - pos["entry"]) * pos["qty"]
    state["cash"] += pos["entry"] * pos["qty"] + pnl
    state["realized_pnl"] += pnl
    record_trade({
        "timestamp": now_ist().isoformat(), "symbol": symbol, "side": "BUY",
        "qty": pos["qty"], "entry": round(pos["entry"], 2),
        "exit": round(exit_price, 2), "stop": round(pos["stop"], 2),
        "target": round(pos["target"], 2), "pnl": round(pnl, 2),
        "reason": reason, "score": score, "strategy": strategy or pos["strategy"],
    })
    log.info("PAPER EXIT %s qty=%s exit=%.2f pnl=%.2f reason=%s",
             symbol, pos["qty"], exit_price, pnl, reason)


def process_symbol(state, symbol, df, prices, risk_blocked=False):
    if df is None or df.empty:
        return
    price = float(df.close.iloc[-1])
    prices[symbol] = price
    pos = state["positions"].get(symbol)
    if pos:
        pos["bars"] += 1
        if price <= pos["stop"]:
            close_position(state, symbol, price, "STOP_LOSS")
        elif price >= pos["target"]:
            close_position(state, symbol, price, "TARGET")
        elif pos["bars"] >= MAX_HOLDING_BARS:
            close_position(state, symbol, price, "TIME_EXIT")
        return

    if risk_blocked:
        return
    signal_data = evaluate(df)
    if not signal_data or signal_data["score"] < MIN_SCORE:
        return
    if now_ist().time() < dt_time(9, 20) or now_ist().time() > dt_time(14, 45):
        return
    if len(state["positions"]) >= MAX_OPEN_POSITIONS:
        return
    if state["last_bar"].get(symbol) == signal_data["bar_time"]:
        return
    equity, _, invested = mark_to_market(state, prices)
    if invested >= equity * MAX_CAPITAL_DEPLOYED_PCT / 100:
        return
    risk_budget = equity * RISK_PER_TRADE_PCT / 100
    risk_per_share = signal_data["entry"] - signal_data["stop"]
    qty_by_risk = int(risk_budget / risk_per_share) if risk_per_share > 0 else 0
    qty_by_capital = int((equity * 0.20) / signal_data["entry"])
    qty = max(0, min(qty_by_risk, qty_by_capital))
    if qty < 1:
        log.info("SKIP %s: calculated paper quantity is zero", symbol)
        return
    entry = signal_data["entry"] * (1 + SLIPPAGE_PCT)
    state["cash"] -= entry * qty
    state["positions"][symbol] = {
        "qty": qty, "entry": entry, "stop": signal_data["stop"],
        "target": signal_data["target"], "bars": 0,
        "strategy": signal_data["strategy"],
    }
    state["last_bar"][symbol] = signal_data["bar_time"]
    log.info("PAPER BUY %s qty=%d entry=%.2f stop=%.2f target=%.2f score=%.1f setup=%s",
             symbol, qty, entry, signal_data["stop"], signal_data["target"],
             signal_data["score"], signal_data["strategy"])


def main():
    if not API_KEY:
        raise RuntimeError("OPENALGO_API_KEY is missing. Check OpenAlgo Python Strategy host configuration.")
    client = api(api_key=API_KEY, host=HOST)
    state = load_state()
    log.info("Starting %s | exchange=%s | symbols=%d | capital=₹%.0f",
             STRATEGY_NAME, EXCHANGE, len(SYMBOLS), STARTING_CAPITAL)
    log.info("PAPER ONLY: no broker order methods are called; positions are stored in a local paper ledger.")
    log.info("OpenAlgo connection: %s", client.ping())

    while not STOP:
        try:
            current_day = now_ist().date().isoformat()
            if state["day"] != current_day:
                state["day"] = current_day
                state["day_start_equity"] = mark_to_market(state, {})[0]
            if now_ist().weekday() >= 5 or not (dt_time(9, 15) <= now_ist().time() <= dt_time(15, 30)):
                save_state(state)
                time.sleep(max(POLL_SECONDS, 60))
                continue

            prices = {}
            equity_before_scan = mark_to_market(state, {})[0]
            daily_loss_limit = float(state.get("day_start_equity", STARTING_CAPITAL)) * MAX_DAILY_LOSS_PCT / 100
            drawdown_limit = float(state.get("equity_peak", STARTING_CAPITAL)) * MAX_DRAWDOWN_PCT / 100
            risk_blocked = (float(state.get("day_start_equity", STARTING_CAPITAL)) - equity_before_scan >= daily_loss_limit or
                            float(state.get("equity_peak", STARTING_CAPITAL)) - equity_before_scan >= drawdown_limit)
            if risk_blocked:
                log.warning("PAPER risk kill-switch active; no new entries this scan.")
            for symbol in SYMBOLS:
                if STOP:
                    break
                try:
                    bars = fetch_bars(client, symbol)
                    process_symbol(state, symbol, bars, prices, risk_blocked=risk_blocked)
                except Exception:
                    log.exception("Symbol scan failed: %s", symbol)

            equity, unrealized, invested = mark_to_market(state, prices)
            state["equity_peak"] = max(float(state.get("equity_peak", STARTING_CAPITAL)), equity)
            day_loss_limit = float(state.get("day_start_equity", STARTING_CAPITAL)) * MAX_DAILY_LOSS_PCT / 100
            drawdown_limit = float(state["equity_peak"]) * MAX_DRAWDOWN_PCT / 100
            if -float(state["realized_pnl"]) > drawdown_limit:
                log.error("PAPER KILL SWITCH: cumulative realized loss breached drawdown threshold.")
            if float(state["day_start_equity"]) - equity >= day_loss_limit:
                log.warning("PAPER DAILY LOSS LIMIT reached; new entries will be blocked.")
            log.info("PAPER SUMMARY equity=₹%.2f cash=₹%.2f invested=₹%.2f unrealized=₹%.2f realized=₹%.2f open=%d",
                     equity, state["cash"], invested, unrealized,
                     state["realized_pnl"], len(state["positions"]))
            save_state(state)
        except Exception:
            log.exception("Main scan cycle failed")
        for _ in range(POLL_SECONDS):
            if STOP:
                break
            time.sleep(1)

    save_state(state)
    log.info("Strategy stopped cleanly; paper ledger saved.")


if __name__ == "__main__":
    main()
