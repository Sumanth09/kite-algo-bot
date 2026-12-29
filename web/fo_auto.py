"""Autonomous, paper-only F&O decision engine.

Uses read-only Upstox market data. It never submits broker orders.
"""
from __future__ import annotations
import threading, time, json, gzip, requests
from pathlib import Path
from datetime import datetime, date, timedelta, time as clock_time
from zoneinfo import ZoneInfo
from urllib.parse import quote
from utils.market_calendar import is_trading_day
from . import fo_lab as lab
from intelligence.public_market_knowledge import PublicTradingKnowledge

TZ = ZoneInfo("Asia/Kolkata")
SETTINGS = Path(__file__).resolve().parent.parent / "data" / "fo_auto_settings.json"
try:
    _saved_settings = json.loads(SETTINGS.read_text())
    _saved_enabled = bool(_saved_settings.get("enabled", False))
    _saved_entries_paused = bool(_saved_settings.get("entries_paused", False))
except Exception:
    _saved_enabled = False
    _saved_entries_paused = False
LOCK = threading.RLock()
STATE = {"enabled": _saved_enabled, "status": "stopped", "stage": "Idle", "last_scan": None,
         "last_decision": "Auto mode is off", "last_error": None, "scans": 0,
         "entries": 0, "exits": 0, "session_checks": 0, "market_guard_skips": 0, "blocked_cycles": 0, "selected": None, "entries_paused": _saved_entries_paused, "symbol_diagnostics": {s: {"status":"Waiting for scan","reasons":[]} for s in ("NIFTY","BANKNIFTY")}}
THREAD = None
RESUME_THREAD = None
STOP = threading.Event()
MAX_PREMIUM = 5000.0
STOP_PCT = 0.25
TARGET_PCT = 0.50
MAX_HOLD_MIN = 90
UNDERLYINGS = lab.UNDERLYINGS
ROOT = Path(__file__).resolve().parent.parent
DIAGNOSTICS_LOG = ROOT / "logs" / "fo_scan_diagnostics.jsonl"
DIAGNOSTICS_MAX_BYTES = 5 * 1024 * 1024
_FUTURES_CACHE = {"date": None, "keys": {}}
_LAST_COMPLETED_BAR_BY_SYMBOL = {}

def _validate_completed_bar(symbol, bar_timestamp, now):
    """Fail closed on stale or replayed 5-minute scan data."""
    bar_age = now - (bar_timestamp + timedelta(minutes=5))
    if bar_age < timedelta(0) or bar_age > timedelta(minutes=10):
        raise RuntimeError(f"Stale completed 5-minute bar for {symbol}: {bar_timestamp.isoformat()}")
    previous_bar = _LAST_COMPLETED_BAR_BY_SYMBOL.get(symbol)
    if previous_bar is not None and bar_timestamp <= previous_bar:
        raise RuntimeError(f"Non-advancing completed bar for {symbol}: {bar_timestamp.isoformat()}")
    _LAST_COMPLETED_BAR_BY_SYMBOL[symbol] = bar_timestamp

def _record_diagnostic(event, symbol=None, status=None, direction=None, reasons=None, checks=None, metrics=None):
    record = {"timestamp": datetime.now(TZ).isoformat(timespec="seconds"), "event": event, "symbol": symbol,
              "status": status, "direction": direction, "reasons": list(reasons or []),
              "checks": dict(checks or {}), "metrics": dict(metrics or {})}
    try:
        DIAGNOSTICS_LOG.parent.mkdir(parents=True, exist_ok=True)
        if DIAGNOSTICS_LOG.exists() and DIAGNOSTICS_LOG.stat().st_size >= DIAGNOSTICS_MAX_BYTES:
            older = DIAGNOSTICS_LOG.with_suffix(".jsonl.1")
            if older.exists(): older.unlink()
            DIAGNOSTICS_LOG.replace(older)
        with DIAGNOSTICS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception as exc:
        with LOCK: STATE["last_error"] = f"Diagnostics write failed: {str(exc)[:160]}"

def _restore_diagnostics():
    if not DIAGNOSTICS_LOG.exists(): return
    latest = {}
    try:
        with DIAGNOSTICS_LOG.open(encoding="utf-8") as f:
            for line in f.readlines()[-500:]:
                try:
                    item = json.loads(line)
                    if item.get("symbol") in UNDERLYINGS:
                        latest[item["symbol"]] = {"status": item.get("status") or item.get("event"),
                            "direction": item.get("direction") or "—", "reasons": item.get("reasons") or [],
                            "checks": item.get("checks") or {}, **(item.get("metrics") or {}),
                            "updated_at": item.get("timestamp")}
                except (ValueError, TypeError): pass
        STATE["symbol_diagnostics"].update(latest)
    except OSError: pass

_restore_diagnostics()

def _expiry(symbol):
    contracts = lab._api("/v2/option/contract", {"instrument_key": UNDERLYINGS[symbol]})
    today = datetime.now(TZ).date()
    expiries = sorted({str(c.get("expiry"))[:10] for c in contracts
                       if c.get("expiry") and str(c.get("expiry"))[:10] >= today.isoformat()})
    if not expiries:
        raise RuntimeError("Upstox returned no upcoming option expiry dates.")
    return expiries[0]

def _front_month_future_key(symbol, now):
    """Resolve nearest unexpired NSE index future from Upstox's instrument master."""
    day = now.date()
    if _FUTURES_CACHE.get("date") == day and symbol in _FUTURES_CACHE.get("keys", {}):
        return _FUTURES_CACHE["keys"][symbol]
    response = requests.get("https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz", timeout=20)
    response.raise_for_status()
    instruments = json.loads(gzip.decompress(response.content))
    now_ms = int(now.timestamp() * 1000)
    matches = [item for item in instruments if item.get("segment") == "NSE_FO"
               and item.get("name") == symbol and item.get("instrument_type") == "FUT"
               and int(item.get("expiry") or 0) >= now_ms and item.get("instrument_key")]
    matches.sort(key=lambda item: int(item.get("expiry") or 0))
    if not matches:
        raise RuntimeError(f"No unexpired {symbol} index future found in Upstox instrument master.")
    if _FUTURES_CACHE.get("date") != day:
        _FUTURES_CACHE.update(date=day, keys={})
    _FUTURES_CACHE["keys"][symbol] = matches[0]["instrument_key"]
    return matches[0]["instrument_key"]


def _futures_session_vwap(symbol, now):
    """Index spot has no traded volume; use front-month future's real volume."""
    key = quote(_front_month_future_key(symbol, now), safe="")
    data = lab._api(f"/v3/historical-candle/intraday/{key}/minutes/1", {})
    candles = data.get("candles", []) if isinstance(data, dict) else []
    parsed = []
    for candle in candles:
        if len(candle) < 6 or candle[5] is None:
            continue
        try:
            stamp = datetime.fromisoformat(str(candle[0]).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=TZ)
            stamp = stamp.astimezone(TZ)
            if stamp.date() != now.date() or stamp + timedelta(minutes=1) > now:
                continue
            volume = float(candle[5] or 0)
            if volume <= 0:
                continue
            high, low, close = float(candle[2]), float(candle[3]), float(candle[4])
            parsed.append((stamp, (high + low + close) / 3.0, close, volume))
        except (TypeError, ValueError, IndexError):
            continue
    parsed.sort(key=lambda item: item[0])
    if len(parsed) < 3:
        raise RuntimeError(f"Insufficient completed, volume-bearing 1-minute {symbol} futures candles for session VWAP.")
    total_volume = sum(item[3] for item in parsed)
    vwap = sum(item[1] * item[3] for item in parsed) / total_volume
    return vwap, parsed[-1][2], key, len(parsed)


def _candles(symbol):
    key = quote(UNDERLYINGS[symbol], safe="")
    now = datetime.now(TZ)
    end = now.date()
    start = end - timedelta(days=7)

    # Historical candles provide indicator warm-up, but Upstox's date-range
    # endpoint can lag the live session. Always merge today's dedicated
    # intraday endpoint; it is the source of truth for the current trading day.
    history_data = lab._api(
        f"/v3/historical-candle/{key}/minutes/5/{end.isoformat()}/{start.isoformat()}", {}
    )
    intraday_data = lab._api(f"/v3/historical-candle/intraday/{key}/minutes/5", {})
    history_candles = history_data.get("candles", []) if isinstance(history_data, dict) else []
    intraday_candles = intraday_data.get("candles", []) if isinstance(intraday_data, dict) else []

    parsed_by_time = {}
    today_completed = 0
    for c in list(history_candles) + list(intraday_candles):
        if len(c) < 6 or c[4] is None:
            continue
        try:
            ts = datetime.fromisoformat(str(c[0]).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=TZ)
            ts = ts.astimezone(TZ)
            if ts + timedelta(minutes=5) > now:
                continue
            bar = (ts, float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5] or 0))
            # Intraday data is appended after history and therefore wins on
            # duplicate timestamps.
            parsed_by_time[ts] = bar
            if ts.date() == end:
                today_completed += 1
        except (TypeError, ValueError, IndexError):
            continue

    if today_completed == 0:
        raise RuntimeError(
            f"Upstox intraday endpoint returned no completed {end.isoformat()} 5-minute bars for {symbol}; refusing stale history."
        )
    bars = [parsed_by_time[k] for k in sorted(parsed_by_time)]
    if len(bars) < 60:
        raise RuntimeError(f"Only {len(bars)} completed 5-minute candles available for {symbol}; skipped.")
    # Reject stale/replayed scans. A fresh scan must contain a newly completed
    # 5-minute bar; repeated cached spot/RSI values cannot trigger an entry.
    bar_timestamp = bars[-1][0]
    _validate_completed_bar(symbol, bar_timestamp, datetime.now(TZ))

    def ema(values, period):
        alpha = 2.0 / (period + 1)
        out = values[0]
        for value in values[1:]:
            out = alpha * value + (1-alpha) * out
        return out

    closes = [b[4] for b in bars]
    changes = [closes[i] - closes[i-1] for i in range(len(closes)-14, len(closes))]
    gains = sum(max(x, 0) for x in changes) / 14
    losses = sum(max(-x, 0) for x in changes) / 14
    rsi = 100.0 if losses == 0 else 100 - 100/(1 + gains/losses)

    # Build completed 15-minute closes from the same completed 5-minute bars.
    groups = {}
    for b in bars:
        bucket_minute = (b[0].minute // 15) * 15
        bucket = b[0].replace(minute=bucket_minute, second=0, microsecond=0)
        groups.setdefault(bucket, []).append(b)
    closes15 = [group[-1][4] for _, group in sorted(groups.items()) if len(group) == 3]
    if len(closes15) < 12:
        raise RuntimeError(f"Not enough completed 15-minute confirmation bars for {symbol}; skipped.")

    fast5, slow5 = ema(closes[-40:], 9), ema(closes[-60:], 21)
    fast15, slow15 = ema(closes15[-30:], 9), ema(closes15[-30:], 21)
    last = closes[-1]
    prev = closes[-2]
    # NSE index spot has no traded volume; use the front-month future's true VWAP.
    vwap, futures_last, futures_key, futures_bars = _futures_session_vwap(symbol, datetime.now(TZ))
    spread = (fast5-slow5)/last if last else 0
    ce_checks = {
        "5m EMA bullish": fast5 > slow5, "15m EMA bullish": fast15 > slow15,
        "price above 5m EMA": last > fast5, "latest candle rising": prev < last,
        "front-month futures VWAP available": vwap is not None, "futures price above VWAP": vwap is not None and futures_last > vwap,
        "EMA separation >= 0.05%": spread >= 0.0005, "RSI in 48–65": 48 <= rsi <= 65,
    }
    pe_checks = {
        "5m EMA bearish": fast5 < slow5, "15m EMA bearish": fast15 < slow15,
        "price below 5m EMA": last < fast5, "latest candle falling": prev > last,
        "front-month futures VWAP available": vwap is not None, "futures price below VWAP": vwap is not None and futures_last < vwap,
        "EMA separation <= -0.05%": spread <= -0.0005, "RSI in 38–52": 38 <= rsi <= 52,
    }
    # Score aligned evidence rather than requiring every indicator to pass.
    # Keep the 5m directional trend as a hard gate; all other confirmations
    # contribute to a transparent 0-100 score. This avoids brittle all-or-none
    # entries while retaining trend discipline.
    weights = {"5m EMA":25, "15m EMA":20, "price vs 5m EMA":10,
               "latest candle":10, "futures vs VWAP":15,
               "EMA separation":10, "RSI":10}
    ce_score = sum((weights["5m EMA"] if ce_checks["5m EMA bullish"] else 0,
                    weights["15m EMA"] if ce_checks["15m EMA bullish"] else 0,
                    weights["price vs 5m EMA"] if ce_checks["price above 5m EMA"] else 0,
                    weights["latest candle"] if ce_checks["latest candle rising"] else 0,
                    weights["futures vs VWAP"] if ce_checks["futures price above VWAP"] else 0,
                    weights["EMA separation"] if ce_checks["EMA separation >= 0.05%"] else 0,
                    weights["RSI"] if ce_checks["RSI in 48–65"] else 0))
    pe_score = sum((weights["5m EMA"] if pe_checks["5m EMA bearish"] else 0,
                    weights["15m EMA"] if pe_checks["15m EMA bearish"] else 0,
                    weights["price vs 5m EMA"] if pe_checks["price below 5m EMA"] else 0,
                    weights["latest candle"] if pe_checks["latest candle falling"] else 0,
                    weights["futures vs VWAP"] if pe_checks["futures price below VWAP"] else 0,
                    weights["EMA separation"] if pe_checks["EMA separation <= -0.05%"] else 0,
                    weights["RSI"] if pe_checks["RSI in 38–52"] else 0))
    threshold = 70
    direction = _entry_direction(ce_checks, pe_checks, ce_score, pe_score, rsi, spread, threshold)
    selected_checks = ce_checks if direction == "CE" else pe_checks
    checks = (selected_checks if direction else {
        **{"CE · " + k: v for k, v in ce_checks.items()},
        **{"PE · " + k: v for k, v in pe_checks.items()}})
    failed = [name for name, passed in checks.items() if not passed]
    failed.append(f"CE score {ce_score}/100; PE score {pe_score}/100; minimum {threshold}")
    return {"direction": direction, "ce_score": ce_score, "pe_score": pe_score,
            "score_threshold": threshold, "last": last, "ema9": fast5, "ema21": slow5,
            "ema9_15m": fast15, "ema21_15m": slow15, "vwap": vwap, "rsi": rsi,
            "completed_bars": len(bars), "bar_timestamp": bar_timestamp.isoformat(), "futures_last": futures_last, "futures_key": futures_key,
            "futures_vwap_bars": futures_bars, "vwap_source": "front-month NSE index futures (volume-weighted)",
            "checks": checks, "failed_checks": failed,
            "recent_5m_candles": [{"time": b[0].isoformat(), "open": b[1], "high": b[2], "low": b[3], "close": b[4], "volume": b[5]} for b in bars[-30:]],
            "signal": "5m + 15m trend, VWAP, EMA separation and RSI aligned"}

def _entry_direction(ce_checks, pe_checks, ce_score, pe_score, rsi, spread, threshold=70):
    """Require directional confirmation and avoid chasing exhausted momentum."""
    bullish = (
        ce_score >= threshold and 48 <= rsi <= 65 and spread >= 0.0005
        and ce_checks["5m EMA bullish"] and ce_checks["15m EMA bullish"]
        and ce_checks["latest candle rising"] and ce_checks["futures price above VWAP"]
    )
    bearish = (
        pe_score >= threshold and 38 <= rsi <= 52 and spread <= -0.0005
        and pe_checks["5m EMA bearish"] and pe_checks["15m EMA bearish"]
        and pe_checks["latest candle falling"] and pe_checks["futures price below VWAP"]
    )
    return "CE" if bullish else ("PE" if bearish else None)


def _candidate(symbol, direction, expiry):
    ch = lab.chain(symbol, expiry)
    if not ch["rows"] or not ch.get("spot"):
        return None, "Option chain or spot unavailable"
    rows = [r for r in ch["rows"] if r["side"] == direction and r.get("ask") and r.get("bid")
            and float(r["ask"]) > 0 and float(r["bid"]) > 0 and r.get("lot_size")]
    rows = [r for r in rows if 0.40 <= abs(float(r["delta"] or 0)) <= 0.60 and
            (float(r["ask"])-float(r["bid"]))/float(r["ask"]) <= 0.035 and
            float(r["volume"] or 0) >= 1000 and float(r["oi"] or 0) >= 10000 and
            float(r.get("bid_qty") or 0) >= int(r["lot_size"]) and
            float(r.get("ask_qty") or 0) >= int(r["lot_size"])]
    rows = [r for r in rows if float(r["ask"])*int(r["lot_size"]) <= MAX_PREMIUM]
    if not rows:
        return None, "No liquid, reasonably priced contract passed delta, spread, volume and OI filters"
    rows.sort(key=lambda r: (abs(float(r["strike"])-float(ch["spot"])),
                             abs(abs(float(r["delta"]))-0.45)))
    selected=rows[0]
    quote=lab.full_quote(selected["instrument_key"])
    if not lab.quote_is_fresh(quote):
        return None, "Selected option quote is stale; skipped"
    if quote["bid"]<=0 or quote["ask"]<=0 or (quote["ask"]-quote["bid"])/quote["ask"]>0.035:
        return None, "Fresh full-market quote has no valid/tight bid-ask spread"
    if quote["bid_qty"]<int(selected["lot_size"]) or quote["ask_qty"]<int(selected["lot_size"]):
        return None, "Fresh full-market depth is below one lot"
    if quote["volume"]<1000 or quote["oi"]<10000:
        return None, "Fresh full-market volume/OI is below threshold"
    selected.update(quote)
    return selected, "5m/15m trend, VWAP, RSI and fresh full-market depth/liquidity filters passed"

def _today_net():
    s = lab.status()
    return float(s.get("today_net_pnl") or 0) + float(s.get("unrealized_pnl") or 0)

def _manage_positions(now):
    current = lab.status()
    if not current.get("positions"):
        return current
    s = lab.refresh_marks()
    for p in list(s.get("positions", [])):
        mark = float(p.get("mark") or 0)
        entry = float(p["entry_price"])
        age = (now - datetime.fromisoformat(p["opened_at"]).replace(tzinfo=TZ)).total_seconds()/60
        reason = None
        peak = float(p.get("peak_mark") or entry)
        trail_floor = max(entry*1.05, peak*0.85) if peak >= entry*1.25 else None
        if mark <= entry*(1-STOP_PCT): reason = "automatic premium stop"
        elif trail_floor is not None and mark <= trail_floor: reason = "trailing profit protection"
        elif mark >= entry*(1+TARGET_PCT): reason = "automatic profit target"
        elif age >= MAX_HOLD_MIN: reason = "maximum holding time"
        elif now.time() >= clock_time(15, 10): reason = "intraday square-off"
        if reason:
            try:
                result = lab.close_paper(p["id"])
                # annotate the recorded trade with the automatic exit reason
                with lab.LOCK:
                    d=lab._load()
                    if d["trades"] and d["trades"][-1].get("id")==p["id"]:
                        d["trades"][-1]["exit_reason"]=reason
                        lab._save(d)
                with LOCK:
                    STATE["exits"] += 1
                    STATE["last_decision"] = f"Exited {p['underlying']} {p['strike']} {p['side']}: {reason}"
            except Exception as exc:
                with LOCK: STATE["last_error"] = str(exc)[:220]
    return lab.status()

def _scan_once():
    now = datetime.now(TZ)
    # Manage any carried position before calendar and entry-window checks.
    s = _manage_positions(now)
    if not is_trading_day(now.date()) or now.time() < clock_time(9,10):
        with LOCK:
            STATE["session_checks"] = int(STATE.get("session_checks", 0)) + 1
            STATE["market_guard_skips"] = int(STATE.get("market_guard_skips", 0)) + 1
        _record_diagnostic("market_guard_skip", status="Holiday/outside scan hours", reasons=["NSE holiday/weekend or before 09:10 IST; no market scan performed"])
        if s.get("positions"):
            with LOCK:
                STATE.update(status="exit_pending", stage="Managing carried position outside entry hours",
                             last_decision="No new entries outside NSE hours. Existing position remains under exit management; exits require a fresh Upstox bid.")
        else:
            with LOCK:
                STATE.update(status="waiting_for_market", stage="Waiting for next NSE session",
                             last_decision="Auto mode is enabled. Waiting for the 09:10 IST F&O scan start; entries remain gated until 09:20.")
        return
    if now.time() >= clock_time(15,10):
        with LOCK:
            STATE["session_checks"] = int(STATE.get("session_checks", 0)) + 1
            STATE["market_guard_skips"] = int(STATE.get("market_guard_skips", 0)) + 1
        _record_diagnostic("market_guard_skip", status="After market session", reasons=["After 15:10 IST; no new market scan performed"])
        if s.get("positions"):
            with LOCK:
                STATE.update(status="exit_pending", stage="Square-off waiting for a fresh bid",
                             last_decision="Intraday square-off is due, but Upstox has not supplied a usable fresh bid. Position remains open; no fake fill recorded.")
        else:
            with LOCK:
                STATE.update(status="waiting_for_market", stage="Waiting for next NSE session",
                             last_decision="Market session ended. No open F&O paper positions.")
        return
    if _today_net() <= -4000:
        with LOCK: STATE["blocked_cycles"] = int(STATE.get("blocked_cycles", 0)) + 1
        _record_diagnostic("entry_block", status="Daily loss limit reached", reasons=["Daily net loss cap ₹4,000 reached"])
        with LOCK:
            STATE.update(status="risk_paused", stage="Daily loss limit reached",
                         last_decision="Position managed; daily net loss cap now blocks further entries.")
        return
    if s.get("positions"):
        with LOCK: STATE["blocked_cycles"] = int(STATE.get("blocked_cycles", 0)) + 1
        _record_diagnostic("entry_block", status="Managing open position", reasons=["One-position-at-a-time rule; existing position is being managed"])
        with LOCK:
            STATE.update(status="managing_position", stage="Managing open paper position")
        return
    with LOCK:
        paused = bool(STATE.get("entries_paused"))
    if paused:
        with LOCK: STATE["blocked_cycles"] = int(STATE.get("blocked_cycles", 0)) + 1
        _record_diagnostic("entry_block", status="Entries paused", reasons=["Auto entries are paused by user setting"])
        with LOCK:
            STATE.update(status="stopped", stage="Stopped after managing open position",
                         last_decision="Auto entries are paused; existing position has been managed and closed.")
        return
    if now.time() >= clock_time(14, 30):
        with LOCK: STATE["blocked_cycles"] = int(STATE.get("blocked_cycles", 0)) + 1
        _record_diagnostic("entry_block", status="Entry cutoff passed", reasons=["No new entries after 14:30 IST"])
        with LOCK:
            STATE.update(status="entry_cutoff", stage="Entry cutoff passed",
                         last_decision="No new entries after 14:30 IST. Existing positions remain under automatic exit management.")
        return
    with LOCK:
        STATE["session_checks"] = int(STATE.get("session_checks", 0)) + 1
    _record_diagnostic("scan_start", status="Scanning NIFTY and BANKNIFTY", reasons=["Scan begins 09:10 IST; order entry remains gated until 09:20"])
    for symbol in ("NIFTY", "BANKNIFTY"):
        with LOCK: STATE["stage"] = f"Checking {symbol} trend and option liquidity"
        try:
            trend = _candles(symbol)
            direction = trend["direction"]
            if now.time() < clock_time(9,20):
                warm_reasons = ["Pre-entry warm-up: order placement disabled until 09:20 IST"] + (trend.get("failed_checks", []) if not direction else [])
                warm_status = "Warm-up signal found; waiting for 09:20 entry window" if direction else "Warm-up: no trend entry"
                metrics = {"spot": trend.get("last"), "rsi": round(trend.get("rsi", 0), 1), "vwap": trend.get("vwap"),
                           "vwap_source": trend.get("vwap_source"), "futures_last": trend.get("futures_last"),
                           "completed_bars": trend.get("completed_bars"), "bar_timestamp": trend.get("bar_timestamp"), "ce_score": trend.get("ce_score"), "pe_score": trend.get("pe_score"), "score_threshold": trend.get("score_threshold")}
                with LOCK:
                    STATE["symbol_diagnostics"][symbol] = {"status": warm_status, "direction": direction or "—",
                        "reasons": warm_reasons, "checks": trend.get("checks", {}), **metrics,
                        "updated_at": now.isoformat(timespec="seconds")}
                    STATE["last_decision"] = f"{symbol}: warm-up scan complete; no entries before 09:20 IST."
                _record_diagnostic("symbol_scan", symbol, warm_status, direction, warm_reasons, trend.get("checks", {}), metrics)
                continue
            # Gemini is the primary F&O directional analyst. Deterministic scores are
            # context only; data-quality, liquidity, execution and risk guards stay hard.
            from intelligence.gemini_fo_advisor import FO_GEMINI
            review = FO_GEMINI.review(symbol, trend, s.get("trades", []))
            ai_gate = FO_GEMINI.decision_gate(review, trend)
            ai_metrics = {"gemini_verdict": (review or {}).get("verdict"),
                          "gemini_direction": (review or {}).get("direction"),
                          "gemini_confidence": (review or {}).get("confidence"),
                          "gemini_rise_probability": (review or {}).get("rise_probability"),
                          "gemini_fall_probability": (review or {}).get("fall_probability"),
                          "gemini_model": (review or {}).get("model"),
                          "gemini_reason": ai_gate.get("reason")}
            if not ai_gate.get("approved"):
                reasons = [ai_gate.get("reason") or "Gemini did not approve the setup"] + list((review or {}).get("reasons", []))
                with LOCK:
                    STATE["symbol_diagnostics"][symbol] = {
                        "status": "Gemini rejected / wait", "direction": "—", "reasons": reasons,
                        "checks": trend.get("checks", {}), "spot": trend.get("last"),
                        "rsi": round(trend.get("rsi", 0), 1), **ai_metrics,
                        "updated_at": now.isoformat(timespec="seconds")}
                    STATE["last_decision"] = f"{symbol}: Gemini WAIT — {ai_gate.get('reason') or 'no approval'}."
                _record_diagnostic("gemini_decision", symbol, "Gemini rejected / wait", "WAIT", reasons,
                    trend.get("checks", {}), {"spot": trend.get("last"), "rsi": round(trend.get("rsi", 0), 1), **ai_metrics})
                continue
            direction = ai_gate["direction"]
            if not direction:
                reasons = trend.get("failed_checks", [])
                with LOCK:
                    STATE["symbol_diagnostics"][symbol] = {
                        "status": "No trend entry", "direction": "—", "reasons": reasons,
                        "checks": trend.get("checks", {}), "spot": trend.get("last"),
                        "rsi": round(trend.get("rsi", 0), 1), "vwap": trend.get("vwap"), "vwap_source": trend.get("vwap_source"),
                        "futures_last": trend.get("futures_last"), "ce_score": trend.get("ce_score"),
                        "pe_score": trend.get("pe_score"), "score_threshold": trend.get("score_threshold"),
                        "updated_at": now.isoformat(timespec="seconds")}
                    STATE["last_decision"] = f"{symbol}: no trend entry; {', '.join(reasons)}."
                _record_diagnostic("symbol_scan", symbol, "No trend entry", None, reasons, trend.get("checks", {}),
                    {"spot": trend.get("last"), "rsi": round(trend.get("rsi", 0), 1), "vwap": trend.get("vwap"),
                     "vwap_source": trend.get("vwap_source"), "futures_last": trend.get("futures_last"),
                     "completed_bars": trend.get("completed_bars"), "bar_timestamp": trend.get("bar_timestamp"), "ce_score": trend.get("ce_score"), "pe_score": trend.get("pe_score"), "score_threshold": trend.get("score_threshold")})
                continue
            expiry = _expiry(symbol)
            option, reason = _candidate(symbol, direction, expiry)
            if not option:
                with LOCK:
                    STATE["symbol_diagnostics"][symbol] = {
                        "status": "Trend found; contract rejected", "direction": direction,
                        "reasons": [reason], "checks": trend.get("checks", {}),
                        "spot": trend.get("last"), "rsi": round(trend.get("rsi", 0), 1),
                        **ai_metrics, "updated_at": now.isoformat(timespec="seconds")}
                    STATE["last_decision"] = f"{symbol}: {reason}."
                _record_diagnostic("symbol_scan", symbol, "Trend found; contract rejected", direction, [reason], trend.get("checks", {}),
                    {"spot": trend.get("last"), "rsi": round(trend.get("rsi", 0), 1)})
                continue
            lot = int(option["lot_size"])
            lab.open_paper({"instrument_key":option["instrument_key"],"underlying":symbol,
                            "side":direction,"expiry":expiry,"qty":lot})
            with LOCK:
                STATE["entries"] += 1
                STATE["selected"] = {"underlying":symbol,"side":direction,"strike":option["strike"],
                    "expiry":expiry,"premium":option["ask"],"lot_size":lot,"spot":trend["last"],
                    "rsi":round(trend["rsi"],1),"reason":reason, **ai_metrics}
                STATE["symbol_diagnostics"][symbol] = {
                    "status": "Paper entry opened", "direction": direction, "reasons": [reason],
                    "checks": trend.get("checks", {}), "spot": trend.get("last"),
                    "rsi": round(trend.get("rsi", 0), 1), **ai_metrics, "updated_at": now.isoformat(timespec="seconds")}
                STATE["last_decision"] = f"Paper BUY {symbol} {option['strike']} {direction}, {lot} units. {reason}."
                STATE["status"] = "position_open"
                STATE["stage"] = "Position opened; automatic exit rules active"
            _record_diagnostic("paper_entry", symbol, "Paper entry opened", direction, [reason], trend.get("checks", {}),
                {"spot": trend.get("last"), "rsi": round(trend.get("rsi", 0), 1), "strike": option.get("strike"),
                 "expiry": expiry, "premium": option.get("ask"), "lot_size": lot, **ai_metrics})
            return
        except Exception as exc:
            with LOCK:
                STATE["symbol_diagnostics"][symbol] = {
                    "status": "Data/scan error", "direction": "—",
                    "reasons": [str(exc)[:220]], "checks": {},
                    "updated_at": now.isoformat(timespec="seconds")}
                STATE["last_decision"] = f"{symbol}: scan error — {str(exc)[:180]}"
            _record_diagnostic("symbol_scan_error", symbol, "Data/scan error", None, [str(exc)[:220]])
            continue
    with LOCK:
        STATE["status"] = "scanning"
        STATE["stage"] = "Scan complete; waiting for next cycle"
    _record_diagnostic("scan_complete", status="Scan complete", reasons=["Both underlyings evaluated; see preceding symbol records"])
    return True

def _seconds_until_next_5m_bar(now):
    """Wait until the next completed 5-minute bar can be observed."""
    seconds = (5 - (now.minute % 5)) * 60 - now.second + 1
    return max(1, min(300, seconds))


def _loop():
    global THREAD
    while not STOP.is_set():
        with LOCK:
            enabled = STATE["enabled"]
        if not enabled:
            break
        try:
            did_scan = _scan_once()
            with LOCK:
                if did_scan:
                    STATE["scans"] += 1
                    STATE["last_scan"] = datetime.now(TZ).isoformat(timespec="seconds")
                STATE["last_error"] = None
                finish_after_position = bool(STATE.get("entries_paused")) and not lab.status().get("positions")
                if finish_after_position:
                    STATE["enabled"] = False
                    STATE["status"] = "stopped"
                    STATE["stage"] = "Stopped"
                    _persist_enabled(False)
            if finish_after_position:
                break
        except Exception as exc:
            with LOCK:
                STATE["status"] = "feed_error"
                STATE["last_error"] = str(exc)[:300]
                STATE["stage"] = "Waiting after market-data or strategy error"
        now = datetime.now(TZ)
        has_positions = bool(lab.status().get("positions"))
        outside_session = (not is_trading_day(now.date()) or now.time() < clock_time(9,20)
                           or now.time() >= clock_time(15,10))
        # Align the final warm-up scan to the 09:20 entry opening, even if the
        # service starts part-way through the 09:10-09:20 preparation window.
        if is_trading_day(now.date()) and clock_time(9,10) <= now.time() < clock_time(9,20):
            next_entry = datetime.combine(now.date(), clock_time(9,20), tzinfo=TZ)
            STOP.wait(max(1, min(300, (next_entry - now).total_seconds())))
        elif has_positions:
            # Tight polling reduces the time between a premium stop being crossed
            # and the next fresh-bid exit attempt. The quote freshness guard remains
            # mandatory; no synthetic or stale-price fills are recorded.
            STOP.wait(5)
        elif outside_session:
            STOP.wait(300)
        else:
            # Flat scanner: align with fresh 5-minute candles instead of
            # repeatedly re-reading the same completed bar every 20 seconds.
            STOP.wait(_seconds_until_next_5m_bar(now))
    with LOCK:
        STATE["status"] = "stopped" if not STATE["enabled"] else STATE["status"]
        STATE["stage"] = "Idle" if not STATE["enabled"] else STATE["stage"]
        THREAD = None

def _persist_enabled(enabled, entries_paused=False):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps({"enabled": bool(enabled), "entries_paused": bool(entries_paused),
                                    "updated_at": datetime.now(TZ).isoformat()}))

def start():
    global THREAD
    with LOCK:
        if THREAD and THREAD.is_alive():
            STATE["enabled"] = True
            return status()
        if not lab._token():
            raise RuntimeError("Connect or reconnect Upstox before starting autonomous F&O paper trading.")
        STATE["enabled"] = True
        # Preserve a pending stop-after-position instruction across a restart.
        STATE["entries_paused"] = bool(STATE.get("entries_paused"))
        _persist_enabled(True, STATE["entries_paused"])
        STATE["status"] = "starting"
        STATE["stage"] = "Starting autonomous paper scanner"
        STOP.clear()
        THREAD = threading.Thread(target=_loop, name="fo-auto-paper", daemon=True)
        THREAD.start()
        return status()

def stop():
    with LOCK:
        open_positions = bool(lab.status().get("positions"))
        if open_positions and THREAD and THREAD.is_alive():
            STATE["entries_paused"] = True
            _persist_enabled(True, True)
            STATE["status"] = "managing_position"
            STATE["stage"] = "No new entries; managing existing position to exit"
            STATE["last_decision"] = "Stop requested. New entries are disabled; the engine will keep managing the open position and stop after it is closed."
            return status()
        STATE["enabled"] = False
        STATE["entries_paused"] = False
        _persist_enabled(False, False)
        STATE["status"] = "stopping"
    STOP.set()
    return status()

def _resume_saved():
    """Resume a previously enabled scanner, retrying transient token/startup delays."""
    while True:
        with LOCK:
            enabled = STATE["enabled"]
            alive = bool(THREAD and THREAD.is_alive())
        if not enabled or alive:
            return
        try:
            start()
            return
        except Exception as exc:
            with LOCK:
                if STATE.get("enabled"):
                    STATE.update(status="waiting_for_connection",
                                 stage="Waiting for Upstox connection; automatic retry active",
                                 last_error=str(exc)[:220],
                                 last_decision="F&O auto-start is enabled. Waiting for Upstox access before scanning; no orders are sent.")
            time.sleep(20)


def resume_on_startup():
    """Called by FastAPI after startup; resume only if the user left auto mode enabled."""
    global RESUME_THREAD
    with LOCK:
        if not STATE.get("enabled"):
            return status()
        if THREAD and THREAD.is_alive():
            return status()
        if RESUME_THREAD and RESUME_THREAD.is_alive():
            return status()
        STATE.update(status="starting", stage="Restoring F&O paper scanner",
                     last_decision="Saved F&O auto mode is enabled; restoring the scanner for this and the next NSE session.")
        RESUME_THREAD = threading.Thread(target=_resume_saved, name="fo-auto-resume", daemon=True)
        RESUME_THREAD.start()
        return status()

def status():
    from intelligence.gemini_fo_advisor import FO_GEMINI
    with LOCK:
        return {**STATE, "gemini": FO_GEMINI.status(), "public_market_knowledge": PublicTradingKnowledge().status(),
            "risk": {"max_premium_per_trade":MAX_PREMIUM,
            "stop_loss_pct":STOP_PCT*100,"profit_target_pct":TARGET_PCT*100,
            "max_hold_minutes":MAX_HOLD_MIN,"max_daily_loss":4000,
            "max_open_positions":1,"scan_start":"09:10","entry_start":"09:20","entry_cutoff":"14:30",
            "square_off":"15:10","paper_only":True},
            "diagnostics_log":"logs/fo_scan_diagnostics.jsonl", "diagnostics_persistent":True,
            "strategy":"Completed 5m + 15m EMA alignment, session VWAP, RSI exhaustion guard and option depth/liquidity confirmation"}
