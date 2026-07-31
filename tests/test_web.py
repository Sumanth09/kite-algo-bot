"""Smoke tests for the web service + FastAPI app (no network)."""
from __future__ import annotations

import pytest

from utils.types import ProductType

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from web.app import create_app  # noqa: E402
from web.service import BotService  # noqa: E402


@pytest.fixture
def client():
    return TestClient(create_app(BotService()))


def test_get_config_exposes_style_and_strategies(client):
    r = client.get("/api/config")
    assert r.status_code == 200
    data = r.json()
    assert "style" in data and "capital" in data
    names = [s["name"] for s in data["_strategy_list"]]
    assert "orb" in names and "swing_pullback" in names


def test_update_config_overrides_are_session_scoped():
    svc = BotService()
    merged = svc.update_config({"capital": 555000, "style": "swing"})
    assert merged["capital"] == 555000
    # Overrides applied to a built AppConfig:
    cfg = svc.load_app_config("backtest")
    assert cfg.capital == 555000
    assert cfg.style == "swing" and cfg.intraday is False
    assert cfg.execution.product is ProductType.CNC


def test_index_and_status_served(client):
    assert client.get("/").status_code == 200
    s = client.get("/api/status").json()
    assert "session" in s and s["session"].get("active") in (False, None)


def test_strategy_enable_override_applies():
    svc = BotService()
    svc.update_config({"strategies_enabled": {"orb": False}})
    cfg = svc.load_app_config("backtest")
    assert cfg.strategies["orb"]["enabled"] is False
