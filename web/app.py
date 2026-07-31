"""FastAPI application exposing the BotService to the browser dashboard.

Thin REST layer: every route delegates to a ``BotService`` method and returns
JSON. Static files (the single-page dashboard) are served from ``web/static``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from web.service import BotService

_STATIC = Path(__file__).resolve().parent / "static"


class ConfigPatch(BaseModel):
    patch: Dict[str, Any]


class BacktestReq(BaseModel):
    style: Optional[str] = None
    days: int = 60
    walkforward: bool = False
    folds: int = 4


class SessionReq(BaseModel):
    mode: str = "paper"
    data_feed: str = "sim"          # "sim" | "live"
    style: Optional[str] = None
    days: int = 30
    speed: float = 0.02


class ScanReq(BaseModel):
    style: Optional[str] = None
    preset: Optional[str] = "nifty100"
    top_n: int = 15


class TokenReq(BaseModel):
    request_token: str


def create_app(service: BotService) -> FastAPI:
    app = FastAPI(title="Kite Algo Bot Dashboard")

    @app.get("/")
    def index():
        return FileResponse(_STATIC / "index.html")

    # ---- config / setup ----
    @app.get("/api/config")
    def get_config():
        return service.get_config()

    @app.post("/api/config")
    def update_config(body: ConfigPatch):
        return service.update_config(body.patch)

    @app.post("/api/config/save")
    def save_config():
        return service.save_config()

    # ---- backtest ----
    @app.post("/api/backtest")
    def backtest(body: BacktestReq):
        return service.start_backtest(body.style, body.days, body.walkforward, body.folds)

    @app.get("/api/backtest/status")
    def backtest_status():
        return service.backtest_status()

    # ---- session (paper/live) ----
    @app.post("/api/session/start")
    def session_start(body: SessionReq):
        return service.start_session(body.mode, body.data_feed, body.style,
                                     body.days, body.speed)

    @app.get("/api/kite/test")
    def kite_test():
        return service.test_kite()

    @app.post("/api/session/stop")
    def session_stop():
        return service.stop_session()

    @app.get("/api/status")
    def status():
        return service.status()

    @app.get("/api/trades")
    def trades():
        return service.trades()

    @app.get("/api/decisions")
    def decisions(limit: int = 60):
        return service.decisions(limit)

    @app.get("/api/events")
    def events(limit: int = 100):
        return service.events(limit)

    # ---- kite auth ----
    @app.get("/api/auth/url")
    def auth_url():
        return service.kite_login_url()

    @app.post("/api/auth/token")
    def auth_token(body: TokenReq):
        return service.kite_exchange_token(body.request_token)

    if _STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")

    return app
