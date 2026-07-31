"""Tests for live-data wiring: driver resolution + data-feed routing.

No real Kite calls — a fake client returns canned instrument dumps.
"""
from __future__ import annotations

import pytest

from data.instruments import InstrumentMaster
from web.service import BotService


class _FakeKite:
    """Mimics KiteBroker: exposes ._kite.instruments(exchange)."""

    class _Inner:
        def instruments(self, exchange):
            dumps = {
                "NSE": [
                    {"tradingsymbol": "RELIANCE", "instrument_token": 111, "tick_size": 0.05, "lot_size": 1, "exchange": "NSE", "segment": "NSE"},
                    {"tradingsymbol": "NIFTY 50", "instrument_token": 256265, "tick_size": 0.05, "lot_size": 1, "exchange": "NSE", "segment": "INDICES"},
                ],
                "CDS": [
                    {"tradingsymbol": "USDINR25JULFUT", "instrument_token": 999, "tick_size": 0.0025, "lot_size": 1000, "exchange": "CDS", "segment": "CDS-FUT"},
                ],
                "MCX": [
                    {"tradingsymbol": "CRUDEOIL25JULFUT", "instrument_token": 888, "tick_size": 1.0, "lot_size": 100, "exchange": "MCX", "segment": "MCX-FUT"},
                ],
            }
            return dumps.get(exchange, [])

    def __init__(self):
        self._kite = self._Inner()


def test_load_from_kite_multi_exchange_and_index():
    im = InstrumentMaster()
    im.load_from_kite(_FakeKite(), symbols=["RELIANCE", "NIFTY 50"], exchanges=("NSE",))
    assert im.token("RELIANCE") == 111
    assert im.token("NIFTY 50") == 256265  # index token loaded from NSE dump


def test_load_drivers_registers_under_canonical_names():
    im = InstrumentMaster()
    resolved = im.load_drivers_from_kite(_FakeKite(), {
        "USDINR": "CDS:USDINR25JULFUT",
        "CRUDEOIL": "MCX:CRUDEOIL25JULFUT",
        "GOLD": "MCX:GOLDNONEXISTENT",   # unresolved -> skipped
    })
    assert set(resolved) == {"USDINR", "CRUDEOIL"}
    # Registered under canonical driver names with the real tokens:
    assert im.token("USDINR") == 999
    assert im.token("CRUDEOIL") == 888
    assert im.get("USDINR").exchange == "CDS"
    assert im.token("GOLD") is None


def test_live_data_session_requires_credentials(monkeypatch):
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    svc = BotService()
    r = svc.start_session(mode="paper", data_feed="live")
    assert r["ok"] is False and "Kite session" in r["error"]


def test_live_orders_with_sim_feed_rejected():
    svc = BotService()
    r = svc.start_session(mode="live", data_feed="sim")
    assert r["ok"] is False and "live Kite data feed" in r["error"]


def test_test_kite_without_creds(monkeypatch):
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_ACCESS_TOKEN", raising=False)
    r = BotService().test_kite()
    assert r["ok"] is False


def test_orchestrator_data_feed_defaults():
    from config.settings import load_config
    from engine.orchestrator import LiveOrchestrator
    cfg = load_config(cli_overrides={"mode": "paper"})
    orch = LiveOrchestrator(cfg)
    assert orch.data_feed == "replay"  # paper defaults to offline replay
