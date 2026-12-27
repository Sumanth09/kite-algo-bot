from datetime import datetime, timedelta
from web import fo_lab


def test_option_charge_estimate_includes_both_sides_and_statutory_costs():
    charges = fo_lab._option_charges(4000, 4400)
    assert charges["brokerage"] == 40
    assert charges["stt"] == 6.60
    assert charges["stamp_duty"] > 0
    assert charges["buy"] > 20
    assert charges["sell"] > 20
    assert charges["total"] == round(charges["buy"] + charges["sell"], 2)


def test_quote_freshness_requires_exchange_timestamp():
    now = fo_lab._now()
    assert fo_lab.quote_is_fresh({"quote_time": now.isoformat()})
    assert not fo_lab.quote_is_fresh({"bid": 100, "ask": 101})
    assert not fo_lab.quote_is_fresh({"quote_time": (now - timedelta(minutes=3)).isoformat()})
    assert not fo_lab.quote_is_fresh({"quote_time": "not-a-timestamp"})


def test_full_quote_normalizes_upstox_depth(monkeypatch):
    now = fo_lab._now().isoformat()
    monkeypatch.setattr(fo_lab, "_api", lambda path, params: {
        "NSE_FO:OPT": {
            "instrument_token": "NSE_FO|123",
            "depth": {
                "buy": [{"price": 100.0, "quantity": 75}],
                "sell": [{"price": 101.0, "quantity": 100}],
            },
            "volume": 25000,
            "oi": 50000,
            "timestamp": now,
            "last_trade_time": "1790000000000",
            "last_price": 100.5,
        }
    })
    quote = fo_lab.full_quote("NSE_FO|123")
    assert quote["bid"] == 100
    assert quote["ask"] == 101
    assert quote["bid_qty"] == 75
    assert quote["ask_qty"] == 100
    assert fo_lab.quote_is_fresh(quote)


def test_status_reports_net_open_pnl_and_keeps_virtual_capital(monkeypatch, tmp_path):
    monkeypatch.setattr(fo_lab, "STATE", tmp_path / "fo_state.json")
    buy_value = 750.0
    entry_fees = fo_lab._option_charges(buy_value)["buy"]
    fo_lab._save({
        "starting_capital": 200000.0,
        "cash": 200000.0 - buy_value - entry_fees,
        "positions": [{
            "id": "p1", "instrument_key": "NSE_FO|123", "underlying": "NIFTY",
            "expiry": "2026-12-24", "strike": 25000.0, "side": "CE", "qty": 75,
            "entry_price": 10.0, "mark": 12.0, "entry_value": buy_value,
            "entry_charges": entry_fees, "peak_mark": 12.0,
            "opened_at": fo_lab._now().isoformat(),
        }],
        "trades": [],
    })
    status = fo_lab.status()
    assert status["starting_capital"] == 200000.0
    assert status["positions"][0]["unrealized_gross_pnl"] == 150.0
    assert status["positions"][0]["unrealized_net_pnl"] < 150.0
    assert status["equity"] < 200000.0 + 150.0


def test_entry_window_blocks_weekend_before_any_api_call(monkeypatch):
    sunday = datetime(2026, 12, 20, 11, 0, tzinfo=fo_lab.TZ)
    monkeypatch.setattr(fo_lab, "_now", lambda: sunday)
    monkeypatch.setattr(fo_lab, "chain", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("API should not be called")))
    try:
        fo_lab.open_paper({
            "instrument_key": "NSE_FO|123", "underlying": "NIFTY",
            "side": "CE", "expiry": "2026-12-24", "qty": 75,
        })
    except ValueError as exc:
        assert "trading days" in str(exc)
    else:
        raise AssertionError("Weekend entry should be blocked")
