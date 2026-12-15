"""Tests for Upstox live-data wiring; no real broker API calls."""
from __future__ import annotations
from data.instruments import Instrument, InstrumentMaster
from web.service import BotService


def test_upstox_instrument_keys_register_under_canonical_driver_names():
    im=InstrumentMaster()
    resolved=im.load_drivers_from_upstox({
        "INDIAVIX":"NSE_INDEX|India VIX",
        "NIFTY 50":"NSE_INDEX|Nifty 50",
    })
    assert set(resolved)=={"INDIAVIX","NIFTY 50"}
    assert im.token("INDIAVIX")=="NSE_INDEX|India VIX"
    assert im.get("INDIAVIX").segment=="NSE_INDEX"


def test_instrument_master_accepts_string_instrument_keys():
    im=InstrumentMaster()
    im.register(Instrument("RELIANCE","NSE_EQ|INE002A01018",tick_size=0.05))
    assert im.token("RELIANCE")=="NSE_EQ|INE002A01018"
    assert im.tick_size("RELIANCE")==0.05


def test_live_data_session_requires_upstox_credentials(monkeypatch):
    monkeypatch.delenv("UPSTOX_API_KEY",raising=False)
    monkeypatch.delenv("UPSTOX_ACCESS_TOKEN",raising=False)
    r=BotService().start_session(mode="paper",data_feed="live")
    assert r["ok"] is False and "Upstox" in r["error"]


def test_live_orders_with_sim_feed_rejected():
    r=BotService().start_session(mode="live",data_feed="sim")
    assert r["ok"] is False and "Upstox live data feed" in r["error"]


def test_upstox_connection_status_reports_disconnected_without_token(monkeypatch):
    monkeypatch.delenv("UPSTOX_ACCESS_TOKEN", raising=False)
    assert BotService().upstox_connection_status()["connected"] is False


def test_upstox_connection_status_validates_profile(monkeypatch):
    from broker.upstox_client import UpstoxBroker
    monkeypatch.setenv("UPSTOX_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(UpstoxBroker, "profile", lambda self: {"user_name": "Test User"})
    result = BotService().upstox_connection_status()
    assert result["connected"] is True
    assert result["user"] == "Test User"


def test_test_upstox_without_token(monkeypatch):
    monkeypatch.delenv("UPSTOX_ACCESS_TOKEN",raising=False)
    assert BotService().test_upstox()["ok"] is False


def test_orchestrator_data_feed_defaults():
    from config.settings import load_config
    from engine.orchestrator import LiveOrchestrator
    cfg=load_config(cli_overrides={"mode":"paper"})
    orch=LiveOrchestrator(cfg)
    assert orch.data_feed=="replay"
