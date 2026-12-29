from datetime import datetime
from web import fo_auto

class FrozenDateTime(datetime):
    fixed = None
    @classmethod
    def now(cls, tz=None):
        return cls.fixed

def test_scan_manages_positions_before_weekend_market_gate(monkeypatch):
    sunday = datetime(2026, 12, 20, 8, 0, tzinfo=fo_auto.TZ)
    FrozenDateTime.fixed = sunday
    managed = []
    monkeypatch.setattr(fo_auto, "datetime", FrozenDateTime)
    monkeypatch.setattr(fo_auto, "_manage_positions", lambda now: managed.append(now) or {"positions": []})
    monkeypatch.setattr(fo_auto, "is_trading_day", lambda day: False)
    fo_auto._scan_once()
    assert managed == [sunday]
    assert fo_auto.STATE["status"] == "waiting_for_market"

def test_scan_keeps_carried_position_in_exit_management_before_open(monkeypatch):
    monday = datetime(2026, 12, 21, 8, 30, tzinfo=fo_auto.TZ)
    FrozenDateTime.fixed = monday
    monkeypatch.setattr(fo_auto, "datetime", FrozenDateTime)
    monkeypatch.setattr(fo_auto, "_manage_positions", lambda now: {"positions": [{"id": "p1"}]})
    monkeypatch.setattr(fo_auto, "is_trading_day", lambda day: True)
    fo_auto._scan_once()
    assert fo_auto.STATE["status"] == "exit_pending"
    assert "Existing position" in fo_auto.STATE["last_decision"]

def test_pre_entry_warmup_scans_but_never_opens_position(monkeypatch, tmp_path):
    warmup = datetime(2026, 12, 22, 9, 15, tzinfo=fo_auto.TZ)
    FrozenDateTime.fixed = warmup
    monkeypatch.setattr(fo_auto, "datetime", FrozenDateTime)
    monkeypatch.setattr(fo_auto, "DIAGNOSTICS_LOG", tmp_path / "fo_scan_diagnostics.jsonl")
    monkeypatch.setattr(fo_auto, "_manage_positions", lambda now: {"positions": []})
    monkeypatch.setattr(fo_auto, "_today_net", lambda: 0.0)
    monkeypatch.setattr(fo_auto, "is_trading_day", lambda day: True)
    monkeypatch.setattr(fo_auto, "_candles", lambda symbol: {"direction": "CE", "checks": {"trend": True},
        "failed_checks": [], "last": 25000, "rsi": 60, "vwap": 24990, "vwap_source": "test",
        "futures_last": 25010, "completed_bars": 60})
    monkeypatch.setattr(fo_auto, "_expiry", lambda symbol: (_ for _ in ()).throw(AssertionError("No contract lookup before 09:20")))
    monkeypatch.setattr(fo_auto.lab, "open_paper", lambda body: (_ for _ in ()).throw(AssertionError("No pre-entry order")))
    fo_auto._scan_once()
    rows = [__import__("json").loads(x) for x in (tmp_path / "fo_scan_diagnostics.jsonl").read_text().splitlines()]
    assert [r["symbol"] for r in rows if r["event"] == "symbol_scan"] == ["NIFTY", "BANKNIFTY"]
    assert all("waiting for 09:20" in r["status"] for r in rows if r["event"] == "symbol_scan")


def test_completed_bar_guard_requires_advancing_fresh_bars():
    from datetime import timedelta
    symbol = "NIFTY_TEST_ADVANCE"
    first = datetime(2026, 12, 24, 10, 0, tzinfo=fo_auto.TZ)
    fo_auto._LAST_COMPLETED_BAR_BY_SYMBOL.pop(symbol, None)
    fo_auto._validate_completed_bar(symbol, first, first + timedelta(minutes=5))
    try:
        fo_auto._validate_completed_bar(symbol, first, first + timedelta(minutes=6))
        assert False, "replayed bar must be rejected"
    except RuntimeError as exc:
        assert "Non-advancing" in str(exc)
    second = first + timedelta(minutes=5)
    fo_auto._validate_completed_bar(symbol, second, second + timedelta(minutes=5))


def test_completed_bar_guard_rejects_stale_cached_bar():
    from datetime import timedelta
    symbol = "BANKNIFTY_TEST_STALE"
    old = datetime(2026, 12, 24, 9, 30, tzinfo=fo_auto.TZ)
    try:
        fo_auto._validate_completed_bar(symbol, old, old + timedelta(minutes=20))
        assert False, "stale bar must be rejected"
    except RuntimeError as exc:
        assert "Stale completed" in str(exc)


def test_candles_merge_today_intraday_over_stale_history(monkeypatch):
    from datetime import timedelta

    now = datetime(2026, 12, 28, 10, 4, tzinfo=fo_auto.TZ)
    FrozenDateTime.fixed = now
    monkeypatch.setattr(fo_auto, "datetime", FrozenDateTime)
    monkeypatch.setattr(fo_auto, "_validate_completed_bar", lambda symbol, stamp, current: None)
    monkeypatch.setattr(fo_auto, "_futures_session_vwap", lambda symbol, current: (25000.0, 25010.0, "NSE_FO|TEST", 10))

    history = []
    start = datetime(2026, 12, 24, 10, 0, tzinfo=fo_auto.TZ)
    for i in range(60):
        stamp = start + timedelta(minutes=5 * i)
        price = 24900.0 + i
        history.append([stamp.isoformat(), price, price + 2, price - 1, price + 1, 1000])

    intraday = []
    start_today = datetime(2026, 12, 28, 9, 15, tzinfo=fo_auto.TZ)
    for i in range(10):
        stamp = start_today + timedelta(minutes=5 * i)
        price = 25000.0 + i
        intraday.append([stamp.isoformat(), price, price + 2, price - 1, price + 1, 1000])

    def fake_api(path, params):
        if "/intraday/" in path:
            return {"candles": list(reversed(intraday))}
        return {"candles": list(reversed(history))}

    monkeypatch.setattr(fo_auto.lab, "_api", fake_api)
    result = fo_auto._candles("NIFTY")
    assert result["bar_timestamp"].startswith("2026-12-28T09:55:00")
    assert result["completed_bars"] == 69


def test_candles_refuse_stale_history_when_intraday_is_empty(monkeypatch):
    from datetime import timedelta
    import pytest

    now = datetime(2026, 12, 28, 10, 4, tzinfo=fo_auto.TZ)
    FrozenDateTime.fixed = now
    monkeypatch.setattr(fo_auto, "datetime", FrozenDateTime)
    history = []
    start = datetime(2026, 12, 24, 10, 0, tzinfo=fo_auto.TZ)
    for i in range(60):
        stamp = start + timedelta(minutes=5 * i)
        price = 24900.0 + i
        history.append([stamp.isoformat(), price, price + 2, price - 1, price + 1, 1000])

    def fake_api(path, params):
        return {"candles": []} if "/intraday/" in path else {"candles": list(reversed(history))}

    monkeypatch.setattr(fo_auto.lab, "_api", fake_api)
    with pytest.raises(RuntimeError, match="no completed 2026-12-28 5-minute bars"):
        fo_auto._candles("NIFTY")


def test_flat_scanner_waits_for_next_five_minute_bar():
    at = datetime(2026, 12, 28, 10, 7, 43, tzinfo=fo_auto.TZ)
    assert fo_auto._seconds_until_next_5m_bar(at) == 138


def _direction_checks(side):
    if side == "PE":
        return {
            "5m EMA bearish": True, "15m EMA bearish": True,
            "latest candle falling": True, "futures price below VWAP": True,
        }
    return {
        "5m EMA bullish": True, "15m EMA bullish": True,
        "latest candle rising": True, "futures price above VWAP": True,
    }


def test_f_and_o_rejects_exhausted_bearish_rsi_even_with_high_score():
    checks = _direction_checks("PE")
    assert fo_auto._entry_direction(checks, {}, 0, 100, 32.4, -0.001) is None


def test_f_and_o_accepts_confirmed_bearish_setup_inside_rsi_band():
    checks = _direction_checks("PE")
    assert fo_auto._entry_direction({}, checks, 0, 100, 42.0, -0.001) == "PE"


def test_f_and_o_requires_candle_confirmation_and_rejects_overbought_call():
    ce = _direction_checks("CE")
    ce["latest candle rising"] = False
    assert fo_auto._entry_direction(ce, {}, 100, 0, 55.0, 0.001) is None
    ce["latest candle rising"] = True
    assert fo_auto._entry_direction(ce, {}, 100, 0, 68.0, 0.001) is None


def test_f_and_o_premium_stop_is_tighter_than_previous_loss_guard():
    assert fo_auto.STOP_PCT == 0.25
