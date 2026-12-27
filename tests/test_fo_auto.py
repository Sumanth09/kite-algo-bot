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
