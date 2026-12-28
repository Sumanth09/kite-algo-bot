"""Independent, paper-only multi-factor engine sharing the primary read-only candle feed."""
from __future__ import annotations
import json, threading, os
from datetime import datetime, time
from pathlib import Path
import pandas as pd
from intelligence.gemini_advisor import GeminiAdvisor
from intelligence.adaptive_controller import AdaptiveController
from intelligence.intermarket.assets import sector_of

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "logs" / "intelligent_paper_state.json"
CAPITAL = 200000.0
MAX_POSITIONS = 5
RISK_FRACTION = 0.0035
MAX_EXPOSURE = 0.60
SLIPPAGE = 0.0005
ROUND_TRIP_COST = 0.0015
MAX_COST_TO_RISK_RATIO = 0.25
MIN_NET_REWARD_R = 1.5
MIN_EXPECTED_NET_PROFIT = 150.0  # INR, after estimated round-trip charges
ENTRY_START = time(9, 20)
ENTRY_CUTOFF = time(13, 30)
SQUARE_OFF_TIME = time(15, 10)
MAX_DAILY_LOSS_FRACTION = 0.015
DOWNTREND_MIN_EXCESS_RETURN = 3.0
DOWNTREND_MIN_RELATIVE_VOLUME = 1.50
DOWNTREND_5M_MIN_RELATIVE_VOLUME = 1.30
HIGH_VOLATILITY_SCORE_BUFFER = 5.0
HIGH_VOLATILITY_RISK_MULTIPLIER = 0.50


def passes_deterministic_score_gate(score: float, required_score: float) -> bool:
    """Never allow an AI review band to bridge a deterministic score shortfall."""
    try:
        return float(score) >= float(required_score)
    except (TypeError, ValueError):
        return False


def downtrend_relative_strength_qualified(stock_return_pct: float, index_return_pct: float,
                                           price: float, ema20: float, ema50: float,
                                           relative_volume: float, prior_high: float) -> bool:
    """Permit only exceptional long-only leaders while the broad index trends down."""
    values = (stock_return_pct, index_return_pct, price, ema20, ema50, relative_volume, prior_high)
    try:
        if not all(pd.notna(float(v)) for v in values):
            return False
    except (TypeError, ValueError):
        return False
    excess_return = float(stock_return_pct) - float(index_return_pct)
    return (
        float(stock_return_pct) > 0.0
        and excess_return >= DOWNTREND_MIN_EXCESS_RETURN
        and float(price) > float(ema20) > float(ema50)
        and float(relative_volume) >= DOWNTREND_MIN_RELATIVE_VOLUME
        and float(price) > float(prior_high)
    )


def daily_realized_net_pnl(trades: list[dict], trading_date) -> float:
    """Sum closed paper-trade net P&L for one trading date."""
    total = 0.0
    for trade in trades:
        closed_at = trade.get("closed_at")
        if not closed_at:
            continue
        try:
            closed_date = datetime.fromisoformat(str(closed_at).replace("Z", "+00:00")).date()
            if closed_date == trading_date:
                total += float(trade.get("net_pnl", 0) or 0)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def daily_loss_limit_reached(trades: list[dict], trading_date, capital: float = CAPITAL) -> bool:
    """Pause fresh entries after 1.5% realized daily loss; exits remain active."""
    return daily_realized_net_pnl(trades, trading_date) <= -(float(capital) * MAX_DAILY_LOSS_FRACTION)


def execution_stress_summary(trades: list[dict], extra_slippage_bps: float = 3.0) -> dict:
    """Revalue closed trades with additional adverse slippage on both entry and exit.

    This is a diagnostic stress test only; it does not alter simulated fills or
    the engine's live paper decisions.
    """
    bps = max(0.0, float(extra_slippage_bps))
    drag = 0.0
    stressed_total = 0.0
    wins = losses = 0
    grouped = {}
    for trade in trades:
        try:
            qty = max(0.0, float(trade.get("qty", 0) or 0))
            entry = max(0.0, float(trade.get("entry", 0) or 0))
            exit_price = max(0.0, float(trade.get("exit", 0) or 0))
            net = float(trade.get("net_pnl", 0) or 0)
        except (TypeError, ValueError):
            continue
        extra_cost = (entry + exit_price) * qty * (bps / 10000.0)
        stressed = net - extra_cost
        drag += extra_cost
        stressed_total += stressed
        wins += int(stressed > 0)
        losses += int(stressed < 0)
        key = f"{trade.get('regime', 'unknown')}|{trade.get('strategy', 'unknown')}"
        row = grouped.setdefault(key, {"regime": trade.get("regime", "unknown"),
            "strategy": trade.get("strategy", "unknown"), "trades": 0,
            "base_net_pnl": 0.0, "stressed_net_pnl": 0.0})
        row["trades"] += 1
        row["base_net_pnl"] += net
        row["stressed_net_pnl"] += stressed
    for row in grouped.values():
        row["base_net_pnl"] = round(row["base_net_pnl"], 2)
        row["stressed_net_pnl"] = round(row["stressed_net_pnl"], 2)
    return {
        "extra_slippage_bps_per_fill": bps,
        "assumption": "Additional adverse slippage applied to both entry and exit; charges already included in base net P&L.",
        "trades": len(trades),
        "base_net_pnl": round(sum(float(t.get("net_pnl", 0) or 0) for t in trades), 2),
        "stressed_net_pnl": round(stressed_total, 2),
        "additional_slippage_drag": round(drag, 2),
        "profitable_trades_after_stress": wins,
        "losing_trades_after_stress": losses,
        "by_regime_strategy": sorted(grouped.values(), key=lambda x: (x["regime"], x["strategy"])),
    }


def intrabar_exit_reference(position: dict, bar: dict):
    """Conservative long exit from OHLC: stop-first; gap stops fill at open."""
    try:
        stop, target = float(position["stop"]), float(position["target"])
        op, high, low = float(bar.get("open")), float(bar.get("high")), float(bar.get("low"))
        if not all(pd.notna(v) for v in (stop, target, op, high, low)):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    if low <= stop:
        return ("stop", min(op, stop))
    if high >= target:
        return ("target", target)
    return None


def sector_position_limit_reached(symbol: str, positions: dict, max_per_sector: int = 2) -> bool:
    """Return True when another mapped-sector position would exceed the limit."""
    sector = sector_of(symbol)
    if sector == "other":
        return False
    return sum(1 for held in positions if sector_of(held) == sector) >= max_per_sector


def downtrend_5m_confirmation(frame: pd.DataFrame) -> bool:
    """Require two completed bullish 5m candles, EMA support and a fresh breakout."""
    try:
        data = frame[["open", "high", "low", "close", "volume"]].copy()
        if not isinstance(data.index, pd.DatetimeIndex):
            data.index = pd.to_datetime(data.index)
        bars = data.resample("5min").agg({
            "open": "first", "high": "max", "low": "min",
            "close": "last", "volume": "sum"
        }).dropna()
        # Exclude the still-forming 5-minute bucket.
        last_minute = data.index[-1].minute if len(data) else -1
        if last_minute % 5 != 4:
            bars = bars.iloc[:-1]
        if len(bars) < 61:
            return False
        c = bars.close.astype(float)
        e20 = c.ewm(span=20, adjust=False).mean().iloc[-1]
        e50 = c.ewm(span=50, adjust=False).mean().iloc[-1]
        recent = bars.iloc[-2:]
        prior_high = bars.high.shift(1).rolling(6, min_periods=6).max().iloc[-1]
        prior_volume = bars.volume.shift(1).rolling(10, min_periods=10).mean().iloc[-1]
        two_bullish = bool((recent.close.astype(float) > recent.open.astype(float)).all())
        both_hold_ema20 = bool((recent.close.astype(float) > e20).all())
        volume_ok = (pd.notna(prior_volume) and prior_volume > 0
                     and float(bars.iloc[-1].volume) >= DOWNTREND_5M_MIN_RELATIVE_VOLUME * float(prior_volume))
        breakout_ok = pd.notna(prior_high) and float(bars.iloc[-1].close) > float(prior_high)
        return bool(two_bullish and both_hold_ema20 and volume_ok and breakout_ok and e20 > e50)
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def high_volatility_5m_confirmation(frame: pd.DataFrame) -> bool:
    """Fail closed unless completed 5-minute candles confirm sustained buying."""
    try:
        data = frame[["open", "high", "low", "close", "volume"]].copy()
        if not isinstance(data.index, pd.DatetimeIndex):
            data.index = pd.to_datetime(data.index)
        bars = data.resample("5min").agg({
            "open": "first", "high": "max", "low": "min",
            "close": "last", "volume": "sum"
        }).dropna()
        if len(data) and data.index[-1].minute % 5 != 4:
            bars = bars.iloc[:-1]
        if len(bars) < 21:
            return False
        close = bars.close.astype(float)
        ema20 = close.ewm(span=20, adjust=False).mean().iloc[-1]
        recent = bars.iloc[-2:]
        bullish = bool((recent.close.astype(float) > recent.open.astype(float)).all())
        above_ema = bool((recent.close.astype(float) > ema20).all())
        prior_volume = bars.volume.iloc[-12:-2].astype(float).mean()
        volume_ok = prior_volume > 0 and float(recent.volume.iloc[-1]) >= 1.15 * prior_volume
        no_fade = float(recent.close.iloc[-1]) >= float(recent.close.iloc[-2])
        return bool(bullish and above_ema and volume_ok and no_fade)
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def downtrend_index_recovery_confirmation(frame: pd.DataFrame | None) -> bool:
    """Require a short-term index bounce without a fresh lower low."""
    try:
        if frame is None or len(frame) < 4:
            return False
        close = frame["close"].astype(float)
        low = frame["low"].astype(float)
        recent_floor = float(low.iloc[-4:-1].min())
        return bool(float(close.iloc[-1]) > float(close.iloc[-2])
                    and float(low.iloc[-1]) >= recent_floor)
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def log_downtrend_decision(payload: dict) -> None:
    """Append an auditable snapshot without changing trade or portfolio state."""
    try:
        path = ROOT / "logs" / "downtrend_entry_audit.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, default=str, allow_nan=False) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def five_minute_atr(frame: pd.DataFrame, period: int = 14) -> float | None:
    """Mean range of 14 aggregated 5-minute bars for robust intraday stops."""
    try:
        data = frame[["high", "low", "close"]].copy()
        if not isinstance(data.index, pd.DatetimeIndex): data.index = pd.to_datetime(data.index)
        bars = data.resample("5min").agg({"high":"max", "low":"min", "close":"last"}).dropna()
        if len(bars) < period: return None
        v = (bars.high-bars.low).rolling(period, min_periods=period).mean().iloc[-1]
        return float(v) if pd.notna(v) and float(v)>0 else None
    except (KeyError, TypeError, ValueError): return None


def upstox_intraday_charges(buy_price: float, sell_price: float, quantity: int) -> float:
    """Estimated NSE cash intraday fees using Upstox's published 2026 tariff."""
    qty = max(int(quantity), 1)
    buy_value, sell_value = buy_price*qty, sell_price*qty
    turnover = buy_value+sell_value
    brokerage = min(20.0, buy_value*0.001)+min(20.0, sell_value*0.001)
    stt = sell_value*0.00025
    exchange = turnover*0.0000307
    stamp = buy_value*0.00003
    sebi = turnover*0.000001
    gst = 0.18*(brokerage+exchange)
    return brokerage+stt+exchange+stamp+sebi+gst


def cost_adjusted_metrics(entry: float, stop: float, target: float, quantity: int = 100) -> dict:
    """Estimate round-trip friction against the planned stop and target."""
    qty = max(int(quantity), 1)
    expected_exit = target*(1-SLIPPAGE)
    charges = upstox_intraday_charges(entry, expected_exit, qty)
    cost_per_share = charges/qty
    stop_exit = stop*(1-SLIPPAGE)
    stop_risk = max(entry-stop_exit, 0.01)
    net_reward = expected_exit-entry-cost_per_share
    net_stop_risk = stop_risk+cost_per_share
    return {"cost_per_share":cost_per_share, "total_charges":charges,
            "expected_net_profit":net_reward*qty,
            "cost_to_risk":cost_per_share/stop_risk,
            "net_reward_r":net_reward/max(net_stop_risk,0.01)}


class IntelligentPaperEngine:
    """Separate virtual book; no broker/API order method is imported or called."""
    def __init__(self, capital: float = CAPITAL):
        self.capital = float(capital)
        self.lock = threading.RLock()
        self.positions = {}
        self.trades = []
        self.candidates = []
        self.last_bar = {}
        self.last_entry_day = {}
        self.started_at = None
        self.feed_attached = False
        self.last_update = None
        self.ai_advisor = GeminiAdvisor()
        self.adaptive = AdaptiveController(ROOT / "logs" / "intelligent_adaptive_learning_postfix.json")
        self.current_regime = "waiting_for_market_data"
        self.regime_detail = {}
        self.bars_evaluated = 0
        self.setups_seen = 0
        self.rejected_setups = 0
        self.last_rejection = None
        self.symbols_seen = set()
        self.last_symbol = None
        self.no_setup_count = 0
        self.accepted_entries = 0
        self.rejection_reasons = {}
        self.activity = []
        self._load()
        # Do not seed adaptive memory from reset archives or pre-fix trades.
        self.ai_advisor.update_trade_outcomes(self.trades)

    def _note_activity(self, symbol, stage, reason=None, score=None, timestamp=None):
        item = {"symbol": symbol, "stage": stage, "reason": reason,
                "score": round(float(score), 1) if score is not None else None,
                "timestamp": str(timestamp or self.last_update or "")}
        self.activity.insert(0, item)
        self.activity = self.activity[:20]
        if reason:
            self.rejection_reasons[reason] = self.rejection_reasons.get(reason, 0) + 1

    def _reject(self, symbol, reason, regime=None, score=None):
        self.rejected_setups += 1
        self.last_rejection = {"symbol": symbol, "reason": reason, "regime": regime,
                               "score": score, "timestamp": self.last_update}
        self._note_activity(symbol, "Rejected", reason, score)

    def _load(self):
        try:
            d = json.loads(STATE.read_text())
            self.capital = float(d.get("capital", self.capital))
            self.positions = d.get("positions", {})
            self.trades = d.get("trades", [])[-3000:]
            self.last_entry_day = d.get("last_entry_day", {})
        except (OSError, ValueError, TypeError):
            pass

    def _save(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"capital":self.capital,"positions":self.positions,
            "trades":self.trades[-3000:],"last_entry_day":self.last_entry_day,
            "updated_at":self.last_update}, default=str))
        tmp.replace(STATE)

    @staticmethod
    def _num(x, default=0.0):
        try:
            v=float(x)
            return v if pd.notna(v) else default
        except (TypeError,ValueError):
            return default

    def _market_regime(self, market_data, index_symbol):
        if not market_data or not index_symbol:
            return "unknown", {"reason": "broad-index data unavailable"}
        idx = market_data.get_frame(index_symbol)
        if idx is None or len(idx) < 55:
            return "unknown", {"reason": "waiting for 55 index candles"}
        c, h, l = idx["close"].astype(float), idx["high"].astype(float), idx["low"].astype(float)
        ema20_series = c.ewm(span=20, adjust=False).mean()
        ema50_series = c.ewm(span=50, adjust=False).mean()
        e20, e50 = ema20_series.iloc[-1], ema50_series.iloc[-1]
        ema20_slope_pct = self._num((e20 - ema20_series.iloc[-6]) / max(abs(self._num(c.iloc[-1])), 0.01) * 100)
        tr = pd.concat([h-l, (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
        up, down = h.diff(), -l.diff()
        plus = pd.Series(0.0, index=idx.index).where(~((up > down) & (up > 0)), up)
        minus = pd.Series(0.0, index=idx.index).where(~((down > up) & (down > 0)), down)
        pdi = 100 * plus.ewm(alpha=1/14, adjust=False).mean() / atr.replace(0, float("nan"))
        mdi = 100 * minus.ewm(alpha=1/14, adjust=False).mean() / atr.replace(0, float("nan"))
        dx = 100 * (pdi-mdi).abs() / (pdi+mdi).replace(0, float("nan"))
        adx = self._num(dx.ewm(alpha=1/14, adjust=False).mean().iloc[-1])
        price = self._num(c.iloc[-1])
        atr_pct = self._num(atr.iloc[-1] / price * 100) if price else 0
        median_vol = self._num((atr / c * 100).rolling(50, min_periods=20).median().iloc[-1])
        if median_vol > 0 and atr_pct > median_vol * 1.5:
            regime = "high_volatility"
        elif price > e20 > e50 and adx >= 18 and ema20_slope_pct > 0:
            regime = "uptrend"
        elif price < e20 < e50 and adx >= 18 and ema20_slope_pct < 0:
            regime = "downtrend"
        else:
            regime = "range"
        return regime, {"index": index_symbol, "price": round(price, 2), "ema20": round(self._num(e20), 2),
                        "ema50": round(self._num(e50), 2), "ema20_slope_pct": round(ema20_slope_pct, 4),
                        "adx": round(adx, 1), "atr_pct": round(atr_pct, 3)}

    def on_bar(self, symbol: str, bar: dict, market_data=None, index_symbol=None):
        if symbol.startswith("NIFTY") or symbol.startswith("BANKNIFTY"):
            return
        with self.lock:
            now = bar.get("timestamp", datetime.now())
            if isinstance(now, str):
                now = pd.Timestamp(now).to_pydatetime()
            day = now.date().isoformat()
            frame = market_data.get_frame(symbol) if market_data else None
            if frame is None or len(frame) < 55:
                return
            close = frame["close"].astype(float)
            high, low, vol = frame["high"].astype(float), frame["low"].astype(float), frame["volume"].astype(float)
            px = self._num(close.iloc[-1])
            if px <= 0: return
            # No new setup evaluation after square-off; close any residual position first.
            if now.time() >= SQUARE_OFF_TIME:
                pos = self.positions.get(symbol)
                if pos:
                    pos["last_price"] = px
                    self._close(symbol, px, now, "intraday_squareoff")
                return
            self.bars_evaluated += 1
            self.symbols_seen.add(symbol)
            self.last_symbol = symbol
            self.last_update = now.isoformat() if hasattr(now, "isoformat") else str(now)
            atr = self._num((high-low).rolling(14).mean().iloc[-1])
            if atr <= 0: return
            stop_atr_5m = five_minute_atr(frame)
            ema20 = self._num(close.ewm(span=20, adjust=False).mean().iloc[-1])
            ema50 = self._num(close.ewm(span=50, adjust=False).mean().iloc[-1])
            prev_high = self._num(high.shift(1).rolling(20).max().iloc[-1])
            avgvol = self._num(vol.shift(1).rolling(20).mean().iloc[-1])
            relvol = self._num(vol.iloc[-1] / avgvol, 0) if avgvol > 0 else 0
            ret20 = self._num(close.pct_change(20).iloc[-1] * 100)
            regime, regime_detail = self._market_regime(market_data, index_symbol)
            self.current_regime, self.regime_detail = regime, regime_detail
            index_frame = market_data.get_frame(index_symbol) if market_data and index_symbol else None
            index_return_20 = (self._num(index_frame["close"].astype(float).pct_change(20).iloc[-1] * 100)
                               if index_frame is not None and len(index_frame) >= 21 else None)
            relative_strength_pct = (ret20 - index_return_20) if index_return_20 is not None else None
            downtrend_rs_base = (
                regime == "downtrend" and index_return_20 is not None
                and downtrend_relative_strength_qualified(ret20, index_return_20, px, ema20, ema50, relvol, prev_high)
            )
            # Check a separate, non-overlapping 20-bar window to avoid relying on
            # a single short-lived relative-strength spike.
            prior_stock_return = None
            prior_index_return = None
            prior_excess_return = None
            downtrend_persistent_rs_ok = False
            if regime == "downtrend" and index_frame is not None and len(frame) >= 26 and len(index_frame) >= 26:
                prior_stock_return = self._num(close.iloc[-6] / close.iloc[-26] - 1) * 100
                idx_close = index_frame["close"].astype(float)
                prior_index_return = self._num(idx_close.iloc[-6] / idx_close.iloc[-26] - 1) * 100
                prior_excess_return = prior_stock_return - prior_index_return
                downtrend_persistent_rs_ok = prior_stock_return > 0 and prior_excess_return >= 1.5
            downtrend_5m_ok = downtrend_5m_confirmation(frame) if downtrend_rs_base and downtrend_persistent_rs_ok else False
            downtrend_index_ok = downtrend_index_recovery_confirmation(index_frame) if regime == "downtrend" else False
            downtrend_rs = downtrend_rs_base and downtrend_persistent_rs_ok and downtrend_5m_ok and downtrend_index_ok
            if regime == "downtrend" and (
                downtrend_rs_base or (ret20 > 0 and relative_strength_pct is not None and relative_strength_pct >= 1.5)
            ):
                log_downtrend_decision({
                    "timestamp": self.last_update, "symbol": symbol, "regime": regime,
                    "price": px, "stock_return_20_pct": ret20, "index_return_20_pct": index_return_20,
                    "excess_return_20_pp": relative_strength_pct,
                    "prior_stock_return_20_pct": prior_stock_return,
                    "prior_index_return_20_pct": prior_index_return,
                    "prior_excess_return_20_pp": prior_excess_return,
                    "ema20": ema20, "ema50": ema50, "relative_volume": relvol,
                    "prior_high_20": prev_high, "base_relative_strength_ok": bool(downtrend_rs_base),
                    "persistent_relative_strength_ok": bool(downtrend_persistent_rs_ok),
                    "two_completed_5m_confirmation_ok": bool(downtrend_5m_ok),
                    "index_recovery_confirmation_ok": bool(downtrend_index_ok),
                    "entry_exception_allowed": bool(downtrend_rs)
                })
            # Keep the displayed adaptive threshold synchronized even when no setup qualifies.
            self.adaptive.evaluate(regime, {})
            pos = self.positions.get(symbol)
            if pos:
                pos["last_price"] = px
                pos["high_water"] = max(self._num(pos.get("high_water"), px), px)
                intrabar_exit = intrabar_exit_reference(pos, bar)
                if intrabar_exit:
                    exit_reason, exit_reference = intrabar_exit
                    self._close(symbol, exit_reference, now, exit_reason)
                else:
                    try:
                        opened = datetime.fromisoformat(str(pos.get("opened_at")))
                        held_minutes = (now - opened).total_seconds() / 60.0
                    except (TypeError, ValueError):
                        held_minutes = 0.0
                    risk = self._num(pos.get("entry")) - self._num(pos.get("stop"))
                    unrealized_r = (px - self._num(pos.get("entry"))) / risk if risk > 0 else 0.0
                    if held_minutes >= 45.0 and unrealized_r < 0.5:
                        self._close(symbol, px, now, "time_stop_45m_below_0.5R")
                    else:
                        self._save()
                return
            # Existing positions are managed above; these guards block fresh entries only.
            if now.time() < ENTRY_START:
                return
            if daily_loss_limit_reached(self.trades, now.date(), self.capital):
                self._reject(symbol, "daily_realized_loss_limit_reached", regime)
                return
            if now.time() >= ENTRY_CUTOFF:
                self._reject(symbol, "entry_cutoff_reached", regime)
                return
            # Long-only cash-equity: high volatility is tradable only when the broad index confirms an uptrend.
            index_bullish = (self._num(regime_detail.get("price")) > self._num(regime_detail.get("ema20")) > self._num(regime_detail.get("ema50")) and self._num(regime_detail.get("adx")) >= 20.0)
            rs_aligned = relative_strength_pct is not None and relative_strength_pct >= 0.0
            regime_allowed = ((regime in ("uptrend","high_volatility") and index_bullish and rs_aligned)
                              or (regime == "range" and self._num(regime_detail.get("adx")) >= 18.0 and rs_aligned))
            trade_regime_allowed = regime_allowed
            if self.last_entry_day.get(symbol) == day:
                self._reject(symbol, "already_attempted_today", regime)
                return
            if not regime_allowed:
                if regime == "downtrend":
                    if not downtrend_rs_base:
                        reason = "downtrend_requires_relative_strength"
                    elif not downtrend_persistent_rs_ok:
                        reason = "downtrend_requires_persistent_relative_strength"
                    elif not downtrend_5m_ok:
                        reason = "downtrend_requires_two_5m_confirmations"
                    else:
                        reason = "downtrend_requires_index_recovery_confirmation"
                else:
                    reason = "market_regime_guard"
                self._reject(symbol, reason, regime)
                return
            if len(self.positions) >= MAX_POSITIONS:
                self._reject(symbol, "max_open_positions_reached", regime)
                return
            # Avoid concentrating the independent book in one mapped sector.
            if sector_position_limit_reached(symbol, self.positions, max_per_sector=2):
                self._reject(symbol, "sector_position_limit_reached", regime)
                return
            equity = self._equity()
            exposure = sum(self._num(p["qty"])*self._num(p["last_price"]) for p in self.positions.values())
            if exposure >= equity * MAX_EXPOSURE:
                self._reject(symbol, "max_exposure_reached", regime)
                return
            breakout = px > prev_high and ema20 > ema50 and relvol >= 1.35
            pullback = ema20 > ema50 and px > ema20 and self._num(low.iloc[-1]) <= ema20 + 0.25*atr and relvol >= 1.1
            trend = ema20 > ema50 and ret20 > 1.0 and px > ema20 and relvol >= 1.0
            delta = close.diff()
            avg_gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
            avg_loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
            rsi_series = 100 - 100 / (1 + avg_gain / avg_loss.clip(lower=1e-9))
            rsi = self._num(rsi_series.iloc[-1])
            previous_rsi = self._num(rsi_series.iloc[-2])
            open_px = self._num(frame["open"].iloc[-1]) if "open" in frame.columns else 0.0
            previous_candle_high = self._num(high.shift(1).iloc[-1])
            # A low RSI plus a one-tick uptick is not a reversal. Require a bullish
            # candle, a close through the prior candle high, improving RSI and volume.
            bullish_reversal = (
                open_px > 0 and px > open_px and px > previous_candle_high
                and rsi >= 30 and rsi <= 42 and rsi > previous_rsi + 1.0
            )
            reversion = regime == "range" and self._num(regime_detail.get("adx")) >= 18.0 and rs_aligned and bullish_reversal and relvol >= 1.25
            if regime in ("uptrend", "high_volatility"):
                # Volatile sessions require stronger confirmation and retain the same hard risk limits.
                base = 68 if regime == "high_volatility" else 63
                raw_scores = {"momentum_breakout": base if breakout else 0,
                              "trend_pullback": (base - 3) if pullback else 0,
                              "trend_continuation": (base - 6) if trend else 0}
            else:
                raw_scores = {"range_reversion": 63 if reversion else 0}
            volume_bonus = min(8, max(0, (relvol - 1) * 6))
            trend_gap_pct = max(0.0, (ema20 - ema50) / max(px, 0.01) * 100)
            trend_bonus = min(4.0, trend_gap_pct * 4.0)
            relative_strength_bonus = min(4.0, max(0.0, relative_strength_pct or 0.0) * 1.0)
            rsi_bonus = 2.0 if 50 <= rsi <= 68 else (-5.0 if rsi > 75 else 0.0)
            score_components = {
                "volume": round(volume_bonus, 2),
                "trend_alignment": round(trend_bonus, 2),
                "relative_strength": round(relative_strength_bonus, 2),
                "rsi_quality": round(rsi_bonus, 2),
            }
            raw_scores = {k: max(0.0, v + volume_bonus + trend_bonus
                                 + relative_strength_bonus + rsi_bonus)
                          for k, v in raw_scores.items() if v > 0}
            raw_scores = {k: v for k, v in raw_scores.items() if v > 0}
            if not raw_scores:
                self.no_setup_count += 1
                self._note_activity(symbol, "Scanned", "no_qualifying_setup")
                return
            self.setups_seen += 1
            # Deterministic stretch checks run before GeminiAdvisor and cannot be overridden.
            extension_reference = prev_high if breakout else ema20
            extension_atr = (px - extension_reference) / atr if atr > 0 else float("inf")
            if (rsi > 75 and not pullback) or extension_atr > 0.35:
                why = "rsi_over_75_without_pullback" if rsi > 75 and not pullback else "entry_extended_more_than_0.35_atr"
                self._reject(symbol, why, regime)
                self._note_activity(symbol, "Rejected", why)
                return
            entry_features = {
                "relative_volume": round(relvol, 3),
                "relative_strength_vs_index_pct": round(relative_strength_pct, 3) if relative_strength_pct is not None else 0.0,
                "ema_gap_pct": round((ema20 - ema50) / max(px, 0.01) * 100, 3),
                "rsi14": round(float(rsi), 2),
                "return_20_bars_pct": round(ret20, 3),
                "stop_distance_pct": round((2.5 * stop_atr_5m / px) * 100, 3) if stop_atr_5m else 0.0,
                "breakout": bool(breakout),
                "pullback": bool(pullback),
                "trend_continuation": bool(trend),
            }
            # Adaptive analysis is shadow-only until at least 30 clean
            # post-fix closes exist. Never let reset archives or small samples
            # change the deterministic strategy score or veto an entry.
            adaptive = self.adaptive.evaluate(regime, raw_scores, symbol=symbol, features=entry_features)
            strategy, score = max(raw_scores.items(), key=lambda item: item[1])
            score = min(100.0, score)
            adaptive_shadow = {"scores": adaptive.get("scores", {}),
                "threshold": adaptive.get("threshold"), "vetoes": adaptive.get("vetoes", {}),
                "stats": adaptive.get("stats", {}), "effect_on_decision": "none"}
            candidate_payload = {
                "symbol": symbol, "sector": sector_of(symbol), "price": round(px, 2), "score": round(score, 1),
                "strategy": strategy, "timestamp": self.last_update, "atr": round(atr, 3),
                "relative_volume": round(relvol, 2), "ema20": round(ema20, 2), "ema50": round(ema50, 2),
                "return_20_bars_pct": round(ret20, 2),
                "index_return_20_bars_pct": round(index_return_20, 2) if index_return_20 is not None else None,
                "relative_strength_vs_index_pct": round(relative_strength_pct, 2) if relative_strength_pct is not None else None,
                "downtrend_relative_strength_qualified": bool(downtrend_rs_base),
                "downtrend_5m_confirmation": bool(downtrend_5m_ok), "market_regime": regime,
                "market_regime_detail": regime_detail, "rsi14": round(float(rsi), 1),
                "score_components": score_components,
                "entry_features": entry_features,
                "adaptive_threshold_shadow": adaptive["threshold"], "adaptive_score_adjustments_shadow": adaptive["stats"],
                "adaptive_shadow": adaptive_shadow,
                "historical_similarity_check": adaptive.get("similarity_checks", {}).get(strategy, {}),
                "breakout": bool(breakout), "pullback": bool(pullback), "trend_continuation": bool(trend),
                "stop_distance_pct": round((2.5 * stop_atr_5m / px) * 100, 3) if stop_atr_5m else None,
                "stop_atr_5m": round(stop_atr_5m, 4) if stop_atr_5m else None,
                "stop_atr_timeframe": "5min", "stop_atr_multiplier": 2.5, "target_r_multiple": 2.5,
            }
            # Supply Gemini with actual recent one-minute OHLCV candles, not just indicators.
            recent_1m_candles = []
            for candle_time, candle in frame.tail(30).iterrows():
                item = {"time": str(candle_time)}
                for field in ("open", "high", "low", "close", "volume"):
                    if field in frame.columns: item[field] = round(self._num(candle.get(field)), 4)
                recent_1m_candles.append(item)
            candidate_payload["recent_1m_candles"] = recent_1m_candles
            candidate_payload["gemini_forecast_horizon_minutes"] = [30, 60]
            symbol_history = [t for t in self.trades if t.get("symbol") == symbol][-5:]
            cohort = [t for t in self.trades if t.get("strategy") == strategy and t.get("regime") == regime][-12:]
            candidate_payload["historical_context"] = {
                "same_symbol_recent": [{"net_pnl": t.get("net_pnl"), "strategy": t.get("strategy"), "regime": t.get("regime")} for t in symbol_history],
                "same_strategy_regime": {"sample": len(cohort), "wins": sum(self._num(t.get("net_pnl")) > 0 for t in cohort), "net_pnl": round(sum(self._num(t.get("net_pnl")) for t in cohort), 2)},
                "note": "Closed paper trades only; small samples are weak evidence."}
            self.candidates.insert(0, {**{k: candidate_payload[k] for k in ("symbol","price","score","strategy","timestamp","market_regime")},
                                       "adaptive_threshold_shadow": adaptive["threshold"], "atr": round(atr, 3),
                "stop_distance_pct": round((2.5 * stop_atr_5m / px) * 100, 3) if stop_atr_5m else None,
                "stop_atr_5m": round(stop_atr_5m, 4) if stop_atr_5m else None,
                "stop_atr_timeframe": "5min", "stop_atr_multiplier": 2.5, "decision": "shortlisted"})
            # Keep the visible shortlist genuinely ranked, not merely newest-first.
            self.candidates.sort(key=lambda row: (self._num(row.get("score")), str(row.get("timestamp") or "")),
                                 reverse=True)
            self.candidates = self.candidates[:25]
            candidate_row = next((row for row in self.candidates if row.get("symbol") == symbol and row.get("timestamp") == candidate_payload["timestamp"]), self.candidates[0])
            pattern_veto = adaptive.get("vetoes", {}).get(strategy)
            candidate_row["historical_pattern_check"] = {
                "blocked": bool(pattern_veto),
                "mode": "active_evidence_based_pattern_veto",
                "reason": (pattern_veto.get("reason") if pattern_veto else
                           "no repeated losing pattern met the minimum evidence threshold"),
                "sample": adaptive.get("stats", {}).get(strategy, {}).get("trades", 0),
                "symbol_sample": adaptive.get("stats", {}).get(strategy, {}).get("symbol_trades", 0),
                "similar_setup": adaptive.get("similarity_checks", {}).get(strategy, {}),
                "veto_details": pattern_veto,
            }
            # Apply only repeated losses for the same regime/strategy or a
            # feature-similar setup. A symbol's own history can reduce confidence
            # but never veto that symbol. Reset archives are never seeded here.
            if pattern_veto:
                reason = "historical_losing_pattern_veto"
                self._reject(symbol, reason, regime, score)
                self.last_rejection["pattern_evidence"] = pattern_veto
                candidate_row["decision"] = "rejected_historical_pattern"
                return
            if not trade_regime_allowed:
                self._reject(symbol, "high_volatility_index_not_bullish", regime, score)
                candidate_row["decision"] = "shadow_only_regime_rejected"
                return
            if regime == "high_volatility" and not high_volatility_5m_confirmation(frame):
                self._reject(symbol, "high_volatility_requires_completed_5m_confirmation", regime, score)
                candidate_row["decision"] = "rejected_5m_confirmation"
                return
            # Use the adaptive regime threshold, including any evidence-backed
            # regime-loss buffer. The old near-threshold Gemini band accidentally
            # admitted under-threshold setups without checking an AI approval.
            # Gemini is the primary directional analyst after this deterministic quality gate.
            required_score = float(adaptive.get("threshold", 65.0)) + (HIGH_VOLATILITY_SCORE_BUFFER if regime == "high_volatility" else 0.0)
            candidate_row["required_score"] = round(required_score, 1)
            score_gap = max(0.0, required_score - score)
            candidate_row["score_gap_to_threshold"] = round(score_gap, 2)
            if not passes_deterministic_score_gate(score, required_score):
                self._reject(symbol, "score_below_deterministic_regime_threshold", regime, score)
                self.last_rejection["threshold"] = round(required_score, 1)
                self.last_rejection["score_gap"] = round(score_gap, 2)
                candidate_row["decision"] = "rejected_score"
                return
            if stop_atr_5m is None:
                self._reject(symbol, "insufficient_5m_atr_history", regime, score)
                candidate_row["decision"] = "rejected_insufficient_5m_history"
                return
            entry = px * (1+SLIPPAGE)
            # Wider 5-minute volatility stop; quantity scales down to unchanged equity-risk budget.
            stop_distance = max(2.5 * stop_atr_5m, 0.01)
            stop = entry - stop_distance
            # Target is defined from the actual stop distance. The 0.5% floor
            # remains only in sizing, so quantity is conservative without
            # overstating the strategy's planned reward multiple.
            risk_per_share = max(stop_distance, entry*0.005)
            target = entry + 2.5*stop_distance
            if not (stop < entry < target):
                self._reject(symbol, "invalid_buy_stop_target_geometry", regime, score)
                return
            # Estimate broker charges using Upstox's per-order ₹20 / 0.1% cap,
            # statutory levies and the proposed quantity; iterate sizing to convergence.
            max_qty = int(max(0, equity*MAX_EXPOSURE-exposure)/entry)
            risk_fraction = RISK_FRACTION * (HIGH_VOLATILITY_RISK_MULTIPLIER if regime == "high_volatility" else 1.0)
            qty = min(int((equity*risk_fraction)/risk_per_share), max_qty)
            if qty <= 0:
                self._reject(symbol, "position_size_zero_after_risk_limits", regime, score)
                return
            for _ in range(5):
                cost_metrics = cost_adjusted_metrics(entry, stop, target, qty)
                next_qty = min(int((equity*risk_fraction)/(risk_per_share+cost_metrics["cost_per_share"])), max_qty)
                if next_qty == qty: break
                qty = next_qty
                if qty <= 0: break
            if qty <= 0:
                self._reject(symbol, "position_size_zero_after_risk_limits", regime, score)
                return
            cost_metrics = cost_adjusted_metrics(entry, stop, target, qty)
            estimated_cost_per_share = cost_metrics["cost_per_share"]
            estimated_total_charges = cost_metrics["total_charges"]
            cost_to_risk = cost_metrics["cost_to_risk"]
            net_reward_r = cost_metrics["net_reward_r"]
            candidate_row.update({
                "stop_distance_pct": round(stop_distance / entry * 100, 3),
                "stop_atr_5m": round(stop_atr_5m, 4), "stop_atr_timeframe": "5min", "stop_atr_multiplier": 2.5,
                "estimated_cost_to_risk_pct": round(cost_to_risk * 100, 1),
                "net_reward_r": round(net_reward_r, 2),
                "estimated_round_trip_cost_per_share": round(estimated_cost_per_share, 4),
                "estimated_total_charges": round(estimated_total_charges, 2), "estimated_quantity": qty,
                "expected_net_profit": round(cost_metrics["expected_net_profit"], 2),
                "minimum_expected_net_profit": MIN_EXPECTED_NET_PROFIT,
            })
            expected_friction = estimated_total_charges + (entry + target) * qty * SLIPPAGE
            expected_gross = (target - entry) * qty
            from strategies.quality import gross_target_covers_friction
            if not gross_target_covers_friction(expected_gross, expected_friction):
                self._reject(symbol, "planned_gross_below_3x_charges_and_slippage", regime, score)
                candidate_row["decision"] = "rejected_thin_expected_move"
                return
            if cost_metrics["expected_net_profit"] < MIN_EXPECTED_NET_PROFIT:
                self._reject(symbol, "expected_net_profit_below_minimum", regime, score)
                self.last_rejection.update({
                    "expected_net_profit": round(cost_metrics["expected_net_profit"], 2),
                    "minimum_expected_net_profit": MIN_EXPECTED_NET_PROFIT,
                    "estimated_round_trip_cost": round(estimated_total_charges, 2),
                    "estimated_quantity": qty,
                })
                candidate_row["decision"] = "rejected_minimum_net_profit"
                return
            if cost_to_risk > MAX_COST_TO_RISK_RATIO:
                self._reject(symbol, "estimated_costs_too_high_vs_stop_risk", regime, score)
                self.last_rejection.update({
                    "cost_to_risk_pct": round(cost_to_risk*100,1),
                    "stop_distance_pct": round(stop_distance / entry * 100, 3),
                    "stop_atr_5m": round(stop_atr_5m, 4), "stop_atr_timeframe": "5min", "stop_atr_multiplier": 2.5,
                    "atr": round(atr, 3),
                    "net_reward_r": round(net_reward_r, 2),
                })
                candidate_row["decision"] = "rejected_costs"
                return
            if net_reward_r < MIN_NET_REWARD_R:
                self._reject(symbol, "net_reward_r_below_minimum", regime, score)
                self.last_rejection["net_reward_r"] = round(net_reward_r,2)
                candidate_row["decision"] = "rejected_net_reward"
                return
            candidate_payload["execution_risk"] = {
                "stop_distance_pct": round(stop_distance / entry * 100, 3),
                "estimated_round_trip_charges_inr": round(estimated_total_charges, 2),
                "estimated_cost_to_risk_pct": round(cost_to_risk * 100, 1),
                "net_reward_r": round(net_reward_r, 2),
                "expected_net_profit_inr": round(cost_metrics["expected_net_profit"], 2),
                "minimum_expected_net_profit_inr": MIN_EXPECTED_NET_PROFIT,
            }
            # Gemini is primary for direction and candidate selection after hard deterministic checks.
            # Missing, late or invalid Gemini output fails closed: no paper entry is opened.
            ai_timeout = float(os.getenv("GEMINI_PRIMARY_REVIEW_TIMEOUT_SECONDS", "32"))
            ai_review = self.ai_advisor.review(candidate_payload, timeout=ai_timeout)
            ai_gate = self.ai_advisor.directional_gate(ai_review)
            if ai_review:
                candidate_row.update({
                    "ai_verdict": ai_review.get("verdict", "CAUTION"),
                    "ai_direction": ai_review.get("direction", "SIDEWAYS"),
                    "ai_probabilities": ai_review.get("probabilities", {}),
                    "ai_confidence": self._num(ai_review.get("confidence")),
                    "ai_horizon_minutes": ai_review.get("horizon_minutes"),
                    "ai_reasons": ai_review.get("reasons", []),
                    "ai_risk_flags": ai_review.get("risk_flags", []),
                    "ai_review_status": "primary_completed",
                    "ai_effect_on_decision": "primary",
                    "ai_decision": ai_gate.get("action"),
                })
            else:
                candidate_row["ai_review_status"] = "primary_unavailable_fail_closed"
                candidate_row["ai_effect_on_decision"] = "primary_required"
            if not ai_gate.get("approved"):
                reason = str(ai_gate.get("reason") or "gemini_did_not_approve_bullish_direction")
                self._reject(symbol, reason, regime, score)
                self.last_rejection.update({
                    "gemini_direction": ai_review.get("direction") if ai_review else None,
                    "gemini_verdict": ai_review.get("verdict") if ai_review else None,
                    "gemini_confidence": ai_review.get("confidence") if ai_review else None,
                    "gemini_probabilities": ai_review.get("probabilities") if ai_review else None,
                    "gemini_reason": reason,
                })
                candidate_row["decision"] = "rejected_by_gemini_primary"
                return
            self.positions[symbol] = {"symbol":symbol,"side":"BUY","qty":qty,"entry":round(entry,2),
                "last_price":px,"stop":round(stop,2),"target":round(target,2),
                "estimated_round_trip_cost":round(estimated_total_charges,2),
                "expected_net_profit":round(cost_metrics["expected_net_profit"],2),
                "cost_to_risk_pct":round(cost_to_risk*100,1),"net_reward_r":round(net_reward_r,2),
                "opened_at":now.isoformat(),"strategy":strategy,"score":round(score,1),
                "candidate_timestamp":candidate_payload["timestamp"],
                "high_water":px,"atr":round(atr,3),"regime":regime,
                "entry_features":entry_features}
            self.last_entry_day[symbol] = day
            self.accepted_entries += 1
            self._note_activity(symbol, "Paper entry opened", strategy, score)
            candidate_row["decision"] = "paper_entry_opened"
            self.last_update = datetime.now().isoformat()
            self._save()

    def square_off_all(self, now=None):
        """Close every remaining paper position at its latest observed price."""
        now = now or datetime.now()
        with self.lock:
            for symbol, pos in list(self.positions.items()):
                last_price = self._num(pos.get("last_price"), self._num(pos.get("entry")))
                if last_price > 0:
                    self._close(symbol, last_price, now, "intraday_squareoff")

    def _close(self, symbol, price, now, reason):
        p=self.positions.pop(symbol)
        exit_px=price*(1-SLIPPAGE)
        gross=(exit_px-p["entry"])*p["qty"]
        costs=upstox_intraday_charges(p["entry"], exit_px, p["qty"])
        net=gross-costs
        trade={"symbol":symbol,"side":"BUY","qty":p["qty"],"entry":p["entry"],
            "exit":round(exit_px,2),"gross_pnl":round(gross,2),"charges_est":round(costs,2),
            "net_pnl":round(net,2),"strategy":p["strategy"],"score":p["score"],
            "regime":p.get("regime", "unknown"),"opened_at":p["opened_at"],"closed_at":now.isoformat(),"exit_reason":reason,
            "candidate_timestamp":p.get("candidate_timestamp"),
            "entry_features":p.get("entry_features", {})}
        self.trades.append(trade)
        self.adaptive.record(
            trade["regime"], trade["strategy"], net, symbol=symbol,
            trade_id=self.adaptive._trade_id(trade), features=trade.get("entry_features"),
        )
        self.ai_advisor.update_trade_outcomes(self.trades)
        self._save()

    def _equity(self):
        realized=sum(self._num(t.get("net_pnl")) for t in self.trades)
        unreal=sum((self._num(p.get("last_price"))-self._num(p.get("entry")))*self._num(p.get("qty")) for p in self.positions.values())
        return self.capital+realized+unreal

    def _performance_analytics(self):
        grouped = {}
        for trade in self.trades:
            key = f"{trade.get('regime', 'unknown')}|{trade.get('strategy', 'unknown')}"
            row = grouped.setdefault(key, {"regime": trade.get("regime", "unknown"), "strategy": trade.get("strategy", "unknown"),
                "trades": 0, "wins": 0, "gross_pnl": 0.0, "estimated_charges": 0.0, "net_pnl": 0.0})
            row["trades"] += 1
            row["wins"] += int(self._num(trade.get("net_pnl")) > 0)
            row["gross_pnl"] += self._num(trade.get("gross_pnl"))
            row["estimated_charges"] += self._num(trade.get("charges_est"))
            row["net_pnl"] += self._num(trade.get("net_pnl"))
        for row in grouped.values():
            row["win_rate_pct"] = round(100 * row["wins"] / max(1, row["trades"]), 1)
            for field in ("gross_pnl", "estimated_charges", "net_pnl"):
                row[field] = round(row[field], 2)
        return sorted(grouped.values(), key=lambda x: (x["regime"], x["strategy"]))

    def status(self):
        with self.lock:
            realized=sum(self._num(t.get("net_pnl")) for t in self.trades)
            gross_realized=sum(self._num(t.get("gross_pnl")) for t in self.trades)
            charges_realized=sum(self._num(t.get("charges_est")) for t in self.trades)
            unreal=sum((self._num(p.get("last_price"))-self._num(p.get("entry")))*self._num(p.get("qty")) for p in self.positions.values())
            invested=sum(self._num(p.get("entry"))*self._num(p.get("qty")) for p in self.positions.values())
            entry_charges=0.0
            for p in self.positions.values():
                buy_value=self._num(p.get("entry"))*self._num(p.get("qty"))
                brokerage=min(20.0,buy_value*0.001)
                exchange=buy_value*0.0000307
                stamp=buy_value*0.00003
                sebi=buy_value*0.0000001
                entry_charges += brokerage+exchange+stamp+sebi+0.18*(brokerage+exchange)
            available_cash=self.capital+realized-invested-entry_charges
            wins=sum(1 for t in self.trades if self._num(t.get("net_pnl"))>0)
            losses=sum(1 for t in self.trades if self._num(t.get("net_pnl"))<0)
            gp=sum(self._num(t.get("net_pnl")) for t in self.trades if self._num(t.get("net_pnl"))>0)
            gl=abs(sum(self._num(t.get("net_pnl")) for t in self.trades if self._num(t.get("net_pnl"))<0))
            return {"engine":"Intelligent Paper","mode":"PAPER_ONLY","feed_attached":self.feed_attached,
                "status":"running" if self.feed_attached else "waiting_for_primary_live_feed",
                "capital":self.capital,"equity":round(self.capital+realized+unreal,2),
                "available_cash":round(available_cash,2),"invested_value":round(invested,2),
                "estimated_entry_charges":round(entry_charges,2),
                "gross_pnl":round(gross_realized,2),
                "estimated_charges":round(charges_realized,2),
                "net_pnl":round(realized,2),
                "realized_pnl":round(realized,2),"unrealized_pnl":round(unreal,2),
                "positions":list(self.positions.values()),"trades":self.trades[-100:],
                "candidates":self.candidates[:25],"closed_trades":len(self.trades),
                "win_rate":round(100*wins/max(1,wins+losses),1) if self.trades else None,
                "profit_factor":round(gp/gl,2) if gl else (None if not gp else "∞"),
                "last_update":self.last_update,"diagnostics":{"bars_evaluated":self.bars_evaluated,"symbols_evaluated":len(self.symbols_seen),"last_symbol":self.last_symbol,"setups_seen":self.setups_seen,"rejected_setups":self.rejected_setups,"no_setup_count":self.no_setup_count,"accepted_entries":self.accepted_entries,"rejection_reasons":dict(sorted(self.rejection_reasons.items(), key=lambda x: x[1], reverse=True)),"last_rejection":self.last_rejection,"activity":self.activity[:12]},"risk_per_trade_pct":RISK_FRACTION*100,
                "max_positions":MAX_POSITIONS,"entry_start":ENTRY_START.strftime("%H:%M"),"entry_cutoff":ENTRY_CUTOFF.strftime("%H:%M"),"square_off_time":SQUARE_OFF_TIME.strftime("%H:%M"),
                "max_daily_loss_pct":MAX_DAILY_LOSS_FRACTION*100,"daily_realized_net_pnl":daily_realized_net_pnl(self.trades, datetime.now().date()),"minimum_expected_net_profit":MIN_EXPECTED_NET_PROFIT,"downtrend_min_excess_return_pct_points":DOWNTREND_MIN_EXCESS_RETURN,"downtrend_min_relative_volume":DOWNTREND_MIN_RELATIVE_VOLUME,"downtrend_5m_min_relative_volume":DOWNTREND_5M_MIN_RELATIVE_VOLUME,"execution_guard":"No broker connection; simulated fills only",
                "market_regime":self.current_regime,"market_regime_detail":self.regime_detail,
                "adaptive":self.adaptive.status(),"ai_advisor": self.ai_advisor.status(),
                "performance_analytics": self._performance_analytics(),
                "execution_stress": execution_stress_summary(self.trades, extra_slippage_bps=3.0),
                "ai_outcome_audit": self.ai_advisor.outcome_audit(self.trades),
                "ai_shadow_outcome_audit": self.ai_advisor.outcome_audit(self.trades)}
