from data.instruments import InstrumentMaster


def test_instrument_master_resolves_nifty_constituent_be_and_rr_types(monkeypatch):
    import json
    import requests

    rows = [
        {"segment": "NSE_EQ", "instrument_type": "EQ", "trading_symbol": "EQSTOCK",
         "instrument_key": "NSE_EQ|EQ1", "tick_size": 5, "lot_size": 1},
        {"segment": "NSE_EQ", "instrument_type": "BE", "trading_symbol": "BESTOCK",
         "instrument_key": "NSE_EQ|BE1", "tick_size": 5, "lot_size": 1},
        {"segment": "NSE_EQ", "instrument_type": "RR", "trading_symbol": "REIT",
         "instrument_key": "NSE_EQ|RR1", "tick_size": 5, "lot_size": 1},
        {"segment": "BSE_EQ", "instrument_type": "RR", "trading_symbol": "OTHER",
         "instrument_key": "BSE_EQ|OTHER", "tick_size": 5, "lot_size": 1},
    ]

    class Response:
        content = json.dumps(rows).encode()
        def raise_for_status(self):
            pass

    monkeypatch.setattr(requests, "get", lambda *a, **k: Response())
    master = InstrumentMaster()
    assert master.load_from_upstox(["EQSTOCK", "BESTOCK", "REIT"]) == 3
    assert master.token("BESTOCK") == "NSE_EQ|BE1"
    assert master.token("REIT") == "NSE_EQ|RR1"
