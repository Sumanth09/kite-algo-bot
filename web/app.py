"""FastAPI application exposing the BotService to the browser dashboard.

Thin REST layer: every route delegates to a ``BotService`` method and returns
JSON. Static files (the single-page dashboard) are served from ``web/static``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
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
    data_source: str = "synthetic"
    data_interval: Optional[str] = None
    data_start: Optional[str] = None
    data_end: Optional[str] = None


class HistoryDownloadReq(BaseModel):
    start_date: str
    end_date: str
    interval: str = "minute"
    symbols: Optional[list[str]] = None


class SessionReq(BaseModel):
    mode: str = "paper"
    data_feed: str = "live"         # "sim" | "live"; paper mode uses live quotes by default
    style: Optional[str] = None
    days: int = 30
    speed: float = 0.02


class ScanReq(BaseModel):
    style: Optional[str] = None
    preset: Optional[str] = "nifty100"
    top_n: int = 15


def create_app(service: BotService) -> FastAPI:
    app = FastAPI(title="Upstox Algo Bot Dashboard")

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
        return service.start_backtest(body.style, body.days, body.walkforward, body.folds, body.data_source, body.data_interval, body.data_start, body.data_end)

    @app.post("/api/backtest/cancel")
    def backtest_cancel():
        return service.cancel_backtest()

    @app.get("/api/backtest/status")
    def backtest_status():
        return service.backtest_status()

    # ---- persistent historical OHLCV cache ----
    @app.post("/api/history/download")
    def history_download(body: HistoryDownloadReq):
        return service.start_history_download(body.start_date, body.end_date,
                                              body.interval, body.symbols)

    @app.get("/api/history/status")
    def history_status():
        return service.history_status()

    # ---- session (paper/live) ----
    @app.post("/api/session/start")
    def session_start(body: SessionReq):
        return service.start_session(body.mode, body.data_feed, body.style,
                                     body.days, body.speed)

    @app.get("/api/auth/status")
    def auth_status():
        return service.upstox_connection_status()

    @app.get("/api/upstox/test")
    def upstox_test():
        return service.test_upstox()

    @app.post("/api/session/stop")
    def session_stop():
        return service.stop_session()

    @app.get("/api/status")
    def status():
        return service.status()

    @app.get("/api/trades")
    def trades():
        return service.trades()

    @app.get("/api/trades/history")
    def trade_history():
        return service.trade_history()

    @app.get("/api/decisions")
    def decisions(limit: int = 60):
        return service.decisions(limit)

    @app.get("/api/scanner")
    def scanner():
        return service.live_scanner()

    @app.get("/api/intelligence")
    def intelligence():
        return service.intelligence()

    @app.get("/api/events")
    def events(limit: int = 100):
        return service.events(limit)

    # ---- independent intelligent paper engine ----
    @app.get("/api/intelligent/status")
    def intelligent_status():
        return service.intelligent_status()

    @app.get("/api/intelligent/trades")
    def intelligent_trades():
        return service.intelligent_trades()

    # ---- Upstox OAuth ----
    @app.get("/api/auth/url")
    def auth_url():
        return service.upstox_login_url()

    @app.get("/api/auth/callback", response_class=HTMLResponse)
    def auth_callback(code: str = "", state: str = "", error: str = ""):
        if error:
            return HTMLResponse(f"<h2>Upstox login failed</h2><p>{error}</p>", status_code=400)
        result=service.upstox_oauth_callback(code,state)
        if result.get("ok"):
            return HTMLResponse("<h2>Upstox connected successfully.</h2><p>You can close this tab and return to the bot dashboard.</p>")
        return HTMLResponse(f"<h2>Upstox connection failed</h2><p>{result.get('error','Unknown error')}</p>",status_code=400)

    if _STATIC.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")

    return app
