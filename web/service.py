"""BotService — the backend the web dashboard drives.

Wraps the existing engine (config, backtester, orchestrator, intelligence) so the
UI can: edit setup, run backtests, start/stop a paced paper session with live
state, view decisions/trades/positions/events, and handle the Upstox OAuth flow.

Design notes:
  * Config edits are held as in-memory *overrides* applied on top of the YAML
    file, so config.yaml is never clobbered unless the user explicitly saves.
  * Long tasks (backtest, paper replay) run in daemon threads; the UI polls
    ``status()``.
  * Only one live/paper session runs at a time (guarded).
"""
from __future__ import annotations

import json
import copy
import csv
import os
import threading
import time
from datetime import datetime, timedelta, time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional

import yaml

from config.settings import AppConfig, load_config
from utils.logger import get_logger
from utils.types import Mode
from data.history_store import HistoricalDataStore
from engine.intelligent_paper import IntelligentPaperEngine
from intelligence.public_market_knowledge import PublicTradingKnowledge

logger = get_logger("web_service")

_ROOT = Path(__file__).resolve().parent.parent
_LOG_DIR = _ROOT / "logs"


class BotService:
    def __init__(self, config_path: str = "config/config.yaml"):
        self.config_path = str((_ROOT / config_path) if not os.path.isabs(config_path) else config_path)
        self.overrides: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._oauth_state = None

        # session state
        self._orch = None
        self._session_thread: Optional[threading.Thread] = None
        self._session_starting = False
        self._stop_flag = False
        # In-process daily scheduler: paper execution only, using live Upstox data.
        self._scheduler_tz = ZoneInfo("Asia/Kolkata")
        self._scheduler_state: Dict[str, Any] = {
            "enabled": True, "start_time": "09:10", "last_started_date": None,
            "last_error": None, "mode": "paper", "data_feed": "live",
            "retry_after": None,
        }
        self._scheduler_thread: Optional[threading.Thread] = None
        self._session_meta: Dict[str, Any] = {"active": False, "status": "stopped"}
        self._session_progress: Dict[str, Any] = {"status": "stopped", "stage": "Idle", "percent": 0, "processed": 0, "total": 0, "updated_at": None}
        self._progress = 0.0

        # backtest state
        self._bt_thread: Optional[threading.Thread] = None
        self._bt_cancel = threading.Event()
        self._bt_running = False
        self._bt_result: Optional[Dict[str, Any]] = None
        self._bt_error: Optional[str] = None
        self._bt_progress: Dict[str, Any] = {"percent": 0, "stage": "Idle", "activity": [], "updated_at": None, "processed": 0, "total": 0}
        self._bt_stage_started_monotonic = time.monotonic()

        # Persistent Upstox OHLCV cache + asynchronous download state.
        self._history_store = HistoricalDataStore()
        self._history_lock = threading.Lock()
        self._history_running = False
        self._history_error: Optional[str] = None
        self._history_progress: Dict[str, Any] = {"running": False, "stage": "Idle", "processed": 0, "total": 0}

        # screener state
        self._scan_thread: Optional[threading.Thread] = None
        self._scan_running = False
        self._scan_result: Optional[Dict[str, Any]] = None
        self._scan_error: Optional[str] = None

        # Independent intelligent paper scanner: owns a read-only Upstox feed so it
        # continues scanning the full universe even when the primary paper session stops.
        self._intelligent_engine = IntelligentPaperEngine()
        self._public_knowledge = PublicTradingKnowledge()
        self._knowledge_thread = threading.Thread(
            target=self._public_knowledge_scheduler, name="public-market-knowledge", daemon=True
        )
        self._knowledge_thread.start()
        self._intelligent_md = None
        self._intelligent_feed_unhealthy_since = None
        self._intelligent_scanner_state = {"mode":"independent_upstox", "status":"starting",
            "subscribed_symbols":0, "seeded_symbols":0, "last_tick_at":None, "last_error":None}
        self._intelligent_attach_thread = threading.Thread(
            target=self._intelligent_feed_scheduler, name="intelligent-paper-independent-feed", daemon=True
        )
        self._intelligent_attach_thread.start()

        # Start only after all service state has been initialised.
        self._scheduler_thread = threading.Thread(
            target=self._auto_session_scheduler, name="daily-paper-scheduler", daemon=True
        )
        self._scheduler_thread.start()
        self._upstox_auto_auth_state: Dict[str, Any] = {
            "enabled": True, "status": "scheduled", "refresh_time": "08:45",
            "last_refresh_date": None, "last_error": None,
        }
        self._upstox_auth_thread = threading.Thread(
            target=self._auto_upstox_token_scheduler, name="upstox-totp-token-scheduler", daemon=True
        )
        self._upstox_auth_thread.start()

    def _auto_upstox_token_scheduler(self) -> None:
        """Refresh Upstox once each NSE trading day before market hours; never rotate intraday."""
        from utils.market_calendar import is_trading_day
        marker = _ROOT / "data" / "upstox_token_refresh.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            saved = json.loads(marker.read_text()) if marker.exists() else {}
            self._upstox_auto_auth_state["last_refresh_date"] = saved.get("date")
        except Exception:
            logger.warning("Unable to read Upstox token refresh marker; using safe pre-market window only.")
        while True:
            try:
                now = datetime.now(self._scheduler_tz)
                today = now.date().isoformat()
                if not is_trading_day(now.date()):
                    self._upstox_auto_auth_state.update(status="waiting_for_trading_day", last_error=None)
                elif self._upstox_auto_auth_state.get("last_refresh_date") == today and os.getenv("UPSTOX_ACCESS_TOKEN", "").strip():
                    self._upstox_auto_auth_state.update(status="refreshed_today", last_error=None)
                elif now.time() < clock_time(8, 45):
                    self._upstox_auto_auth_state.update(status="scheduled", last_error=None)
                elif (not os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()) or clock_time(8, 45) <= now.time() <= clock_time(9, 5):
                    try:
                        from broker.auth_upstox import exchange_totp_token
                        payload = exchange_totp_token()
                        token = payload["access_token"]
                        _write_env_var(_ROOT / ".env", "UPSTOX_ACCESS_TOKEN", token)
                        os.environ["UPSTOX_ACCESS_TOKEN"] = token
                        tmp = marker.with_suffix(".tmp")
                        tmp.write_text(json.dumps({"date": today, "refreshed_at": now.isoformat(timespec="seconds")}))
                        tmp.replace(marker)
                        self._upstox_auto_auth_state.update(status="refreshed_today", last_refresh_date=today, last_error=None)
                        logger.info("Upstox TOTP access token authenticated successfully.")
                    except Exception as exc:
                        self._upstox_auto_auth_state.update(status="retrying", last_error=str(exc)[:240])
                        logger.warning("Upstox automatic TOTP authentication failed: %s", str(exc)[:240])
                        threading.Event().wait(60)
                        continue
                else:
                    self._upstox_auto_auth_state.update(status="missed_premarket_window",
                        last_error="No token refresh attempted after 09:05 IST to avoid disrupting a live session.")
            except Exception as exc:
                logger.exception("Upstox token scheduler error")
                self._upstox_auto_auth_state.update(status="error", last_error=str(exc)[:240])
            threading.Event().wait(20)

    def upstox_auto_auth_status(self) -> Dict[str, Any]:
        return dict(self._upstox_auto_auth_state)

    def _intelligent_feed_scheduler(self) -> None:
        """Maintain a dedicated, read-only Upstox feed for the Intelligent NIFTY 500 scanner."""
        while True:
            try:
                # Stop the dedicated scanner/feed after square-off; resume at 09:00 IST.
                session_now = datetime.now(self._scheduler_tz)
                if session_now.time() >= clock_time(15, 10) or session_now.time() < clock_time(9, 0):
                    if session_now.time() >= clock_time(15, 10):
                        self._intelligent_engine.square_off_all(session_now.replace(tzinfo=None))
                    if self._intelligent_md is not None:
                        try: self._intelligent_md.stop()
                        except Exception: logger.exception("Unable to stop Intelligent feed after square-off")
                        self._intelligent_md = None
                    self._intelligent_engine.feed_attached = False
                    self._intelligent_scanner_state.update(
                        status="paused_after_squareoff" if session_now.time() >= clock_time(15, 10) else "waiting_for_market_open",
                        subscribed_symbols=0, last_error=None)
                    threading.Event().wait(30)
                    continue
                if self._intelligent_md is None:
                    from data.instruments import InstrumentMaster
                    from data.market_data import MarketDataEngine
                    cfg = self.load_app_config("paper")
                    token = (cfg.upstox_access_token or os.getenv("UPSTOX_ACCESS_TOKEN", "")).strip()
                    if not token:
                        self._intelligent_scanner_state.update(status="waiting_for_upstox", last_error="Upstox access token unavailable")
                        self._intelligent_engine.feed_attached = False
                        threading.Event().wait(15)
                        continue
                    symbols = list(dict.fromkeys(cfg.universe + cfg.index_symbols))
                    instruments = InstrumentMaster()
                    loaded = instruments.load_from_upstox(symbols)
                    if loaded <= 0:
                        raise RuntimeError("Upstox instrument master resolved no Intelligent scanner symbols")
                    md = MarketDataEngine(cfg.bar_interval, instruments)
                    md.register_symbols(symbols)
                    cached = self._history_store.load_universe(symbols, cfg.bar_interval)
                    seeded = 0
                    for sym, frame in cached.items():
                        if len(frame) >= 55:
                            md.seed_history(sym, frame.tail(450))
                            seeded += 1
                    idx = next((s for s in cfg.index_symbols if "NIFTY" in str(s).upper()), None)
                    def on_completed_bar(symbol, bar, feed=md, index_name=idx):
                        self._intelligent_engine.on_bar(symbol, bar, market_data=feed, index_symbol=index_name)
                    md.on_bar(on_completed_bar)
                    md.start_live(token)
                    self._intelligent_md = md
                    self._intelligent_engine.feed_attached = True
                    self._intelligent_engine.started_at = datetime.now().isoformat(timespec="seconds")
                    self._intelligent_scanner_state.update(status="running", subscribed_symbols=len(md._token_symbol),
                        universe_symbols=len(cfg.universe), seeded_symbols=seeded, last_error=None, universe="NIFTY 500")
                    logger.info("Intelligent independent Upstox scanner started: %d symbols subscribed; %d seeded from cache.", len(md._token_symbol), seeded)
                md = self._intelligent_md
                fresh = bool(md and md.last_poll_at and md.connected)
                if fresh:
                    self._intelligent_feed_unhealthy_since = None
                elif md is not None:
                    now_mono = time.monotonic()
                    if self._intelligent_feed_unhealthy_since is None:
                        self._intelligent_feed_unhealthy_since = now_mono
                    elif now_mono - self._intelligent_feed_unhealthy_since >= 30.0:
                        logger.warning("Intelligent Upstox feed unhealthy for %.0fs; recycling the quote poller.",
                                       now_mono - self._intelligent_feed_unhealthy_since)
                        try:
                            md.stop()
                        except Exception:
                            logger.exception("Unable to stop unhealthy Intelligent quote poller")
                        self._intelligent_md = None
                        self._intelligent_feed_unhealthy_since = None
                        self._intelligent_engine.feed_attached = False
                        self._intelligent_scanner_state.update(
                            status="reconnecting",
                            last_error="Quote feed stalled; automatically restarting Upstox polling")
                        threading.Event().wait(2)
                        continue
                self._intelligent_scanner_state.update(status="running" if fresh else "feed_stale",
                    last_tick_at=md.last_live_tick_at if md else None,
                    subscribed_symbols=len(md._token_symbol) if md else 0)
                self._intelligent_engine.feed_attached = fresh
                if not fresh and md and md.last_poll_at:
                    self._intelligent_scanner_state["last_error"] = "Upstox quote polling is not currently fresh"
            except Exception as exc:  # noqa: BLE001
                logger.exception("Intelligent independent feed failed")
                self._intelligent_scanner_state.update(status="retrying", last_error=str(exc)[:300])
                self._intelligent_engine.feed_attached = False
                if self._intelligent_md is not None:
                    try: self._intelligent_md.stop()
                    except Exception: pass
                    self._intelligent_md = None
                threading.Event().wait(20)
                continue
            threading.Event().wait(5)

    def public_knowledge_status(self) -> Dict[str, Any]:
        return self._public_knowledge.status()

    def refresh_public_knowledge(self) -> Dict[str, Any]:
        return self._public_knowledge.refresh()

    def _public_knowledge_scheduler(self) -> None:
        """Refresh public discussion RSS once daily after market close, off the trade path."""
        while True:
            try:
                now = datetime.now(self._scheduler_tz)
                last = self._public_knowledge.status().get("last_refresh")
                last_date = str(last or "")[:10]
                if now.time() >= clock_time(16, 0) and last_date != now.date().isoformat():
                    result = self._public_knowledge.refresh()
                    logger.info("Public market knowledge refreshed: %s community items", result.get("community_items", 0))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Public market knowledge refresh failed: %s", str(exc)[:240])
            threading.Event().wait(300)

    def intelligent_status(self) -> Dict[str, Any]:
        result = self._intelligent_engine.status()
        result["public_market_knowledge"] = self._public_knowledge.status()
        result["scanner"] = dict(self._intelligent_scanner_state)
        diag = result.get("diagnostics", {})
        total = int(self._intelligent_scanner_state.get("universe_symbols") or 0)
        covered = int(diag.get("symbols_evaluated") or 0)
        result["scan_progress"] = {"symbols_covered": covered, "symbols_total": total,
            "coverage_pct": round(min(100.0, covered / total * 100), 1) if total else 0.0,
            "bars_evaluated": int(diag.get("bars_evaluated") or 0),
            "setups_seen": int(diag.get("setups_seen") or 0),
            "rejected": int(diag.get("rejected_setups") or 0),
            "no_setup": int(diag.get("no_setup_count") or 0),
            "accepted_entries": int(diag.get("accepted_entries") or 0),
            "last_symbol": diag.get("last_symbol")}
        return result

    def intelligent_trades(self) -> List[Dict[str, Any]]:
        return list(reversed(self._intelligent_engine.trades[-200:]))

    def _auto_session_scheduler(self) -> None:
        """Start paper-on-live-data once each NSE trading day at/after 09:10 IST.

        Retries while the market is open if Upstox has not yet been re-authorized.
        The scheduler is intentionally in-process and never enables live orders.
        """
        from utils.market_calendar import is_trading_day

        while True:
            try:
                now = datetime.now(self._scheduler_tz)
                today = now.date().isoformat()
                in_start_window = clock_time(9, 10) <= now.time() < clock_time(15, 20)
                retry_after = self._scheduler_state.get("retry_after")
                retry_ready = not retry_after or now >= datetime.fromisoformat(retry_after)
                if (is_trading_day(now.date()) and in_start_window and retry_ready
                        and self._scheduler_state.get("last_started_date") != today
                        and not self._session_meta.get("active")
                        and not self._session_starting):
                    result = self.start_session(mode="paper", data_feed="live")
                    if result.get("ok"):
                        self._scheduler_state["last_started_date"] = today
                        self._scheduler_state["last_error"] = None
                        self._scheduler_state["retry_after"] = None
                        logger.info("Daily paper session scheduled for %s IST.", today)
                    else:
                        message = result.get("error", "Unable to start scheduled paper session.")
                        if message != self._scheduler_state.get("last_error"):
                            logger.warning("Daily paper scheduler: %s", message)
                        self._scheduler_state["last_error"] = message
            except Exception as exc:  # noqa: BLE001
                logger.exception("Daily paper scheduler failed")
                self._scheduler_state["last_error"] = str(exc)
            threading.Event().wait(15)

    # ==================================================================
    # Config
    # ==================================================================
    def _file_config(self) -> Dict[str, Any]:
        with open(self.config_path) as fh:
            return yaml.safe_load(fh) or {}

    def get_config(self) -> Dict[str, Any]:
        """Merged view (file + overrides) for the Setup tab."""
        cfg = self._file_config()
        merged = _deep_merge(cfg, self.overrides)
        # Surface the strategy list with enabled flags + style for the UI.
        strat = merged.get("strategies", {})
        merged["_strategy_list"] = [
            {"name": k, "enabled": bool(v.get("enabled", False)),
             "styles": _strategy_styles(k)}
            for k, v in strat.items()
        ]
        from data.universe import preset_names, resolve_universe, universe_status
        merged["_universe_presets"] = preset_names()
        preset = merged.get("universe_preset") or ""
        if preset:
            merged["universe"] = resolve_universe(preset)
            merged["_universe_status"] = universe_status(preset)
        else:
            merged["_universe_status"] = {"preset": "custom", "source": "manual", "count": len(merged.get("universe", []))}
        return merged

    def update_config(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Merge a UI patch into the in-memory overrides (config.yaml untouched)."""
        self.overrides = _deep_merge(self.overrides, patch)
        return self.get_config()

    def save_config(self) -> Dict[str, Any]:
        """Persist the merged config back to config.yaml (comments not kept)."""
        merged = _deep_merge(self._file_config(), self.overrides)
        merged.pop("_strategy_list", None)
        with open(self.config_path, "w") as fh:
            yaml.safe_dump(merged, fh, sort_keys=False, default_flow_style=False)
        self.overrides = {}
        return self.get_config()

    def load_app_config(self, mode: str) -> AppConfig:
        """Build an AppConfig for a run, applying UI overrides on top of file."""
        cli = {"mode": mode}
        if self.overrides.get("style"):
            cli["style"] = self.overrides["style"]
        if "universe_preset" in self.overrides:
            cli["universe_preset"] = self.overrides["universe_preset"]
        cfg = load_config(self.config_path, cli_overrides=cli)
        self._apply_overrides(cfg)
        return cfg

    def _apply_overrides(self, cfg: AppConfig) -> None:
        o = self.overrides
        if "capital" in o:
            cfg.capital = float(o["capital"])
        # A preset (resolved in load_config) takes precedence over a custom list.
        if o.get("universe") and not o.get("universe_preset"):
            cfg.universe = list(o["universe"])
        for block in ("risk", "scoring", "decision", "events", "intermarket"):
            for k, v in (o.get(block, {}) or {}).items():
                if hasattr(getattr(cfg, block), k):
                    setattr(getattr(cfg, block), k, v)
        for name, enabled in (o.get("strategies_enabled", {}) or {}).items():
            if name in cfg.strategies:
                cfg.strategies[name]["enabled"] = bool(enabled)

    # ==================================================================
    # Historical market-data cache
    # ==================================================================
    def start_history_download(self, start_date: str, end_date: str,
                               interval: str = "minute",
                               symbols: Optional[List[str]] = None) -> Dict[str, Any]:
        if self._history_running:
            return {"ok": False, "error": "A historical-data download is already running."}
        allowed = {"minute", "3minute", "5minute", "10minute", "15minute",
                   "30minute", "60minute", "day"}
        if interval not in allowed:
            return {"ok": False, "error": "Unsupported candle interval."}
        try:
            start = datetime.fromisoformat(start_date)
            end = datetime.fromisoformat(end_date)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Enter valid start and end dates (YYYY-MM-DD)."}
        if start >= end:
            return {"ok": False, "error": "Start date must be before end date."}
        if (end - start).days > 730:
            return {"ok": False, "error": "A single download is limited to a 2-year date range."}
        cfg = self.load_app_config("paper")
        requested = [str(s).strip().upper() for s in (symbols or (cfg.universe + cfg.index_symbols)) if str(s).strip()]
        requested = list(dict.fromkeys(requested))
        if not requested:
            return {"ok": False, "error": "Select at least one symbol."}
        # 500 tradable constituents plus the configured index context symbols.
        if len(requested) > 502:
            return {"ok": False, "error": "Download up to 500 equity constituents plus index context symbols at a time."}
        token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        if not token:
            return {"ok": False, "error": "Upstox is not connected. Connect Upstox first."}
        with self._history_lock:
            if self._history_running:
                return {"ok": False, "error": "A historical-data download is already running."}
            self._history_running = True
            self._history_error = None
            self._history_progress = {
                "running": True, "stage": "Starting", "processed": 0,
                "total": len(requested), "saved_candles": 0,
                "symbols": requested, "interval": interval,
                "from": start.date().isoformat(), "to": end.date().isoformat(),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
        thread = threading.Thread(
            target=self._run_history_download,
            args=(requested, start, end, interval, token), daemon=True,
            name="upstox-history-download",
        )
        thread.start()
        return {"ok": True, "message": "Historical download started."}

    def _run_history_download(self, symbols: List[str], start: datetime,
                              end: datetime, interval: str, token: str) -> None:
        try:
            from data.historical import UpstoxHistorical
            from data.instruments import InstrumentMaster
            instruments = InstrumentMaster()
            loaded = instruments.load_from_upstox(symbols)
            if loaded <= 0:
                raise RuntimeError("Upstox instrument master did not resolve any requested symbols.")
            loader = UpstoxHistorical(token, instruments)
            saved = 0
            missing = []
            for index, symbol in enumerate(symbols, start=1):
                frame = loader.load(symbol, start, end, interval)
                if frame.empty:
                    missing.append(symbol)
                else:
                    saved += self._history_store.save_frame(symbol, interval, frame, "upstox")
                self._history_progress.update({
                    "stage": f"Downloaded {symbol}",
                    "processed": index, "total": len(symbols),
                    "saved_candles": saved, "missing_symbols": missing,
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                })
            self._history_progress.update({
                "running": False, "stage": "Completed",
                "saved_candles": saved, "missing_symbols": missing,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            })
            if saved == 0:
                self._history_error = "Upstox returned no candles for the requested symbols/date range. Check instrument names, interval, date range and Upstox access."
        except Exception as exc:
            logger.exception("Historical data download failed")
            self._history_error = str(exc)
            self._history_progress.update({
                "running": False, "stage": "Failed", "error": str(exc),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            })
        finally:
            self._history_running = False

    def history_status(self) -> Dict[str, Any]:
        return {
            "running": self._history_running,
            "error": self._history_error,
            "progress": self._history_progress,
            "cache": self._history_store.summary(),
        }

    # ==================================================================
    # Backtest
    # ==================================================================
    def start_backtest(self, style: Optional[str] = None, days: int = 60,
                       walkforward: bool = False, folds: int = 4,
                       data_source: str = "synthetic",
                       data_interval: Optional[str] = None,
                       data_start: Optional[str] = None,
                       data_end: Optional[str] = None) -> Dict[str, Any]:
        if self._bt_running:
            return {"ok": False, "error": "A backtest is already running."}
        if data_source not in ("synthetic", "saved"):
            return {"ok": False, "error": "data_source must be synthetic or saved."}
        if data_interval and data_interval not in {"minute", "3minute", "5minute", "10minute", "15minute", "30minute", "60minute", "day"}:
            return {"ok": False, "error": "Unsupported saved-data candle interval."}
        if data_source == "saved" and self._history_store.summary()["total_candles"] == 0:
            return {"ok": False, "error": "No saved historical candles found. Download Upstox history first."}
        if data_start and data_end:
            try:
                if datetime.fromisoformat(data_start) >= datetime.fromisoformat(data_end):
                    return {"ok": False, "error": "Backtest start date must be before end date."}
            except ValueError:
                return {"ok": False, "error": "Invalid backtest date range."}
        if style:
            self.overrides["style"] = style
        self._bt_cancel.clear()
        self._bt_running = True
        self._bt_result = None
        self._bt_error = None
        self._bt_stage_started_monotonic = time.monotonic()
        self._bt_progress = {"percent": 1, "stage": "Starting", "activity": [], "updated_at": datetime.now().isoformat(timespec="seconds"), "processed": 0, "total": 0, "estimated_remaining_seconds": None, "stage_elapsed_seconds": 0}
        self._bt_note(1, "Starting backtest", f"Preparing {days} day(s) using {data_source} market data.")
        self._bt_thread = threading.Thread(
            target=self._run_backtest, args=(days, walkforward, folds, data_source, data_interval, data_start, data_end), daemon=True
        )
        self._bt_thread.start()
        return {"ok": True}

    def _bt_note(self, percent: int, stage: str, message: str,
                 processed: int = 0, total: int = 0) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        if stage != self._bt_progress.get("stage"):
            self._bt_stage_started_monotonic = time.monotonic()
        stage_elapsed = max(0.0, time.monotonic() - self._bt_stage_started_monotonic)
        eta_seconds = None
        # Estimate only once enough simulation events have been processed to
        # smooth out noisy early measurements. ETA is for the current phase.
        if total > 0 and processed >= max(10, int(total * 0.02)) and processed < total:
            eta_seconds = int(stage_elapsed * (total - processed) / max(1, processed))
        activity = self._bt_progress.setdefault("activity", [])
        activity.append({"time": now, "stage": stage, "message": message})
        self._bt_progress.update({"percent": max(0, min(100, int(percent))),
                                  "stage": stage, "detail": message, "updated_at": now,
                                  "processed": int(processed), "total": int(total),
                                  "stage_elapsed_seconds": int(stage_elapsed),
                                  "estimated_remaining_seconds": eta_seconds,
                                  "activity": activity[-40:]})

    def _run_backtest(self, days: int, walkforward: bool, folds: int,
                      data_source: str = "synthetic",
                      data_interval: Optional[str] = None,
                      data_start: Optional[str] = None,
                      data_end: Optional[str] = None) -> None:
        try:
            from backtest.backtester import Backtester
            from data.synthetic import (generate_drivers, generate_drivers_daily,
                                        generate_universe, generate_universe_daily)
            from intelligence.events.synthetic import generate_events

            self._bt_note(5, "Loading configuration", "Applying strategy, risk, style and universe settings.")
            cfg = self.load_app_config("backtest")
            symbols = cfg.universe + cfg.index_symbols
            self._bt_note(10, "Preparing market data", f"Loading {data_source} candles for {len(symbols)} symbols: {', '.join(symbols[:8])}{'…' if len(symbols) > 8 else ''}.")
            if data_source == "saved":
                end = datetime.fromisoformat(data_end) + timedelta(days=1) if data_end else datetime.now()
                if data_start:
                    start = datetime.fromisoformat(data_start)
                else:
                    calendar_days = int(days * 1.7) + 15 if cfg.style == "swing" else int(days * 1.7) + 5
                    start = end - timedelta(days=calendar_days)
                interval = data_interval or cfg.bar_interval
                # Keep strategy timeframe metadata aligned with the actual cached candles.
                cfg.bar_interval = interval
                cached = self._history_store.load_universe(symbols, interval, start, end)
                missing = [s for s in symbols if s not in cached]
                if not cached:
                    raise RuntimeError(f"No saved {interval} candles found for the selected symbols/date range. Download that interval and range first.")
                data = cached
                if not any(symbol in data for symbol in cfg.universe):
                    raise RuntimeError(f"No saved candles found for any tradable universe symbol in the selected {interval} date range. Download the configured stocks as well as the indices.")
                drivers = {}
                events = []
                self._bt_note(25, "Loading saved data", f"Loaded {sum(len(x) for x in data.values()):,} cached {interval} candles across {len(data)} symbols. Missing: {', '.join(missing) if missing else 'none'}.")
            elif cfg.style == "swing":
                n = max(days, 200)
                start = datetime.now() - timedelta(days=int(n * 1.6) + 40)
                data = generate_universe_daily(symbols, start, days=n)
                drivers = generate_drivers_daily(start, days=n)
                events = generate_events(cfg.universe, start, days=n)
            else:
                start = datetime.now() - timedelta(days=40)
                data = generate_universe(symbols, start, days=days)
                drivers = generate_drivers(start, days=days)
                events = generate_events(cfg.universe, start, days=days)

            total_bars = sum(len(frame) for frame in data.values())
            self._bt_note(28, "Preparing simulation", f"Prepared {len(data)} symbol frames, {total_bars:,} candles, {len(drivers)} driver series and {len(events)} events ({data_source}).")
            index_data = {s: data.pop(s) for s in list(cfg.index_symbols) if s in data}
            from strategies import build_strategies
            from analytics.reporter import compute_metrics
            enabled = build_strategies(cfg.strategies, cfg.style)
            if not enabled:
                raise RuntimeError(f"No enabled strategies are configured for {cfg.style} mode.")
            strategy_results, all_diagnostics, all_trades = {}, {}, []
            total_runs = len(enabled)
            self._bt_note(30, "Strategy comparison", f"Testing {total_runs} enabled {cfg.style} strategies independently on identical {data_source} candles. Each gets its own paper account and risk limits.")
            for run_no, strategy in enumerate(enabled, start=1):
                if self._bt_cancel.is_set():
                    raise InterruptedError("Backtest cancelled")
                isolated_cfg = copy.deepcopy(cfg)
                for key in isolated_cfg.strategies:
                    isolated_cfg.strategies[key]["enabled"] = (key == strategy.name)
                bt = Backtester(isolated_cfg)
                self._bt_note(30 + int(64 * (run_no - 1) / total_runs), "Testing strategy", f"Strategy {run_no}/{total_runs}: {strategy.name}")
                def report_progress(percent, stage, message, processed=0, total=0, _n=run_no):
                    overall = 30 + int(64 * ((_n - 1) + percent / 100.0) / total_runs)
                    self._bt_note(overall, f"{strategy.name}: {stage}", message, processed, total)
                metrics_i, _ = bt.run(data, index_data, driver_data=drivers, events=events,
                                      progress_callback=report_progress, cancel_check=self._bt_cancel.is_set)
                diag = bt.last_strategy_diagnostics.get(strategy.name, {})
                strategy_results[strategy.name] = {**metrics_i.as_dict(), **diag}
                all_diagnostics[strategy.name] = diag
                all_trades.extend(bt.last_trades)
            # Aggregate metrics sum independent strategy accounts; this is not shared-capital portfolio P&L.
            combined = compute_metrics(all_trades, cfg.capital * total_runs)
            self._bt_note(97, "Calculating performance", f"Compared {total_runs} strategies; {len(all_trades)} trades across independent runs.")
            self._bt_result = {
                "style": cfg.style, "comparison_mode": "independent_strategy_runs",
                "comparison_note": "Each strategy ran separately on the same candles with its own starting capital and risk limits. Combined totals are not a shared-capital portfolio result.",
                "strategies_tested": total_runs, "data_source": data_source,
                "candles": sum(len(frame) for frame in data.values()) + sum(len(frame) for frame in index_data.values()),
                "metrics": combined.as_dict(), "equity_curve": combined.equity_curve,
                "by_strategy": strategy_results, "strategy_diagnostics": all_diagnostics,
                "trades": [_trade_json(t) for t in sorted(all_trades, key=lambda t: t.exit_time)],
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            }
        except InterruptedError:
            self._bt_result = None
            self._bt_error = None
            self._bt_note(self._bt_progress.get("percent", 0), "Cancelled", "Backtest cancelled by user.")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Backtest failed")
            self._bt_error = str(exc)
        finally:
            if self._bt_error:
                self._bt_note(self._bt_progress.get("percent", 0), "Failed", self._bt_error)
            elif self._bt_result:
                self._bt_note(100, "Completed", f"Backtest completed with {self._bt_result['metrics'].get('trades', 0)} trades.")
            self._bt_running = False

    def cancel_backtest(self) -> Dict[str, Any]:
        if not self._bt_running:
            return {"ok": False, "error": "No backtest is currently running."}
        self._bt_cancel.set()
        self._bt_note(self._bt_progress.get("percent", 0), "Cancelling", "Cancellation requested; waiting for current operation to stop.")
        return {"ok": True, "message": "Cancellation requested."}

    def backtest_status(self) -> Dict[str, Any]:
        return {
            "running": self._bt_running,
            "error": self._bt_error,
            "result": self._bt_result,
            "progress": self._bt_progress,
        }

    # ==================================================================
    # Screener — rank the best trades across a universe (e.g. Nifty 100)
    # ==================================================================
    def start_scan(self, style: Optional[str] = None, preset: Optional[str] = None,
                   top_n: int = 15) -> Dict[str, Any]:
        if self._scan_running:
            return {"ok": False, "error": "A scan is already running."}
        if style:
            self.overrides["style"] = style
        if preset:
            self.overrides["universe_preset"] = preset
        self._scan_running = True
        self._scan_result = None
        self._scan_error = None
        self._scan_thread = threading.Thread(target=self._run_scan, args=(top_n,), daemon=True)
        self._scan_thread.start()
        return {"ok": True}

    def _run_scan(self, top_n: int) -> None:
        try:
            from data.synthetic import (generate_drivers, generate_drivers_daily,
                                        generate_universe, generate_universe_daily)
            from intelligence.events.synthetic import generate_events
            from engine.screener import Screener

            cfg = self.load_app_config("backtest")
            symbols = cfg.universe + cfg.index_symbols
            # A live session's real data takes precedence when available.
            live_data = self._live_scan_frames()
            if live_data is not None:
                data, index_data, driver_data, events = live_data
            elif cfg.style == "swing":
                start = datetime.now() - timedelta(days=400)
                data = generate_universe_daily(symbols, start, days=220)
                driver_data = generate_drivers_daily(start, days=220)
                events = generate_events(cfg.universe, start, days=220)
                index_data = {s: data.pop(s) for s in list(cfg.index_symbols) if s in data}
            else:
                start = datetime.now() - timedelta(days=8)
                data = generate_universe(symbols, start, days=4)
                driver_data = generate_drivers(start, days=4)
                events = generate_events(cfg.universe, start, days=4)
                index_data = {s: data.pop(s) for s in list(cfg.index_symbols) if s in data}

            result = Screener(cfg).scan(data, index_data, driver_data, events, top_n=top_n)
            self._scan_result = {
                "generated_at": result.generated_at, "style": result.style,
                "scanned": result.scanned, "universe": cfg.universe_preset or "custom",
                "suggestions": result.suggestions, "watchlist": result.watchlist,
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Scan failed")
            self._scan_error = str(exc)
        finally:
            self._scan_running = False

    def _live_scan_frames(self):
        """If a session is running, screen its *current* in-memory frames."""
        orch = self._orch
        if orch is None or not self._session_meta.get("active"):
            return None
        try:
            data = {s: orch.md.get_frame(s) for s in orch.cfg.universe}
            data = {s: df for s, df in data.items() if df is not None and not df.empty}
            index_data = {s: orch.md.get_frame(s) for s in orch.cfg.index_symbols}
            index_data = {s: df for s, df in index_data.items() if not df.empty}
            if not data:
                return None
            return data, index_data, None, None
        except Exception:  # noqa: BLE001
            return None

    def scan_status(self) -> Dict[str, Any]:
        return {"running": self._scan_running, "error": self._scan_error,
                "result": self._scan_result}

    def live_suggestions(self, limit: int = 12) -> List[Dict[str, Any]]:
        """Best CURRENT opportunities from a running session's ALLOW decisions."""
        orch = self._orch
        if orch is None:
            return []
        path = _LOG_DIR / f"decisions_{orch.journal.run_id}.jsonl"
        rows = _tail_jsonl(path, 400)
        best: Dict[str, Dict] = {}
        for r in rows:
            if not r.get("trade_allowed"):
                continue
            sym = r.get("symbol")
            if sym not in best or r.get("final_score", 0) > best[sym].get("final_score", 0):
                best[sym] = r
        ranked = sorted(best.values(), key=lambda r: r.get("final_score", 0), reverse=True)
        return ranked[:limit]

    # ==================================================================
    # Paper / live session
    # ==================================================================
    def start_session(self, mode: str = "paper", data_feed: str = "sim",
                      style: Optional[str] = None, days: int = 30,
                      speed: float = 0.02) -> Dict[str, Any]:
        """Start a session.

        ``data_feed``: "sim" (synthetic replay) or "live" (real Upstox market feed).
        ``mode`` is restricted to "paper" (PaperBroker, no real orders).
        Both simulated replay and the Upstox live market feed are supported.
        """
        if mode != "paper":
            if data_feed != "live":
                return {"ok": False, "error": "Live orders require the Upstox live data feed."}
            return {"ok": False, "error": "This deployment is restricted to paper trading. Real Upstox orders are disabled."}
        with self._lock:
            if self._session_meta.get("active") or self._session_starting:
                return {"ok": False, "error": "A session is already running or starting."}
            self._session_starting = True
            self._session_meta = {"active": False, "status": "starting", "mode": "paper", "data_feed": data_feed, "started": datetime.now().isoformat(timespec="seconds")}
            self._session_progress = {"status": "starting", "stage": "Queued", "detail": "Preparing paper session", "percent": 0, "processed": 0, "total": 0, "updated_at": datetime.now().isoformat(timespec="seconds")}
            if style:
                self.overrides["style"] = style
            if data_feed == "live":
                try:
                    result = self._start_live_data(mode)
                except Exception as exc:
                    self._session_starting = False
                    self._session_meta = {"active": False, "status": "failed", "error": str(exc)}
                    self._session_progress.update({"status": "failed", "stage": "Failed", "detail": str(exc), "updated_at": datetime.now().isoformat(timespec="seconds")})
                    raise
                if not result.get("ok"):
                    self._session_starting = False
                    message = result.get("error", "Unable to start paper session.")
                    self._session_meta = {"active": False, "status": "failed", "error": message}
                    self._session_progress.update({"status": "failed", "stage": "Failed", "detail": message, "updated_at": datetime.now().isoformat(timespec="seconds")})
                return result
            if mode == "live":
                self._session_starting = False
                return {"ok": False, "error": "Live orders require the Upstox live data feed."}
            self._stop_flag = False
            self._progress = 0.0
            self._session_thread = threading.Thread(
                target=self._run_paper, args=(days, speed), daemon=True
            )
            self._session_thread.start()
            return {"ok": True, "mode": "paper", "data_feed": "sim"}

    def _run_paper(self, days: int, speed: float) -> None:
        from data.synthetic import (generate_drivers, generate_drivers_daily,
                                    generate_universe, generate_universe_daily)
        from engine.orchestrator import LiveOrchestrator
        from intelligence.events.synthetic import generate_events
        from replay import ReplayFeeder
        try:
            cfg = self.load_app_config("paper")
            self._session_progress.update({"status": "starting", "stage": "Generating synthetic history", "detail": f"Preparing {len(cfg.universe)} stocks and {len(cfg.index_symbols)} indices for offline replay", "percent": 5, "processed": 0, "total": len(cfg.universe) + len(cfg.index_symbols), "updated_at": datetime.now().isoformat(timespec="seconds")})
            if cfg.style == "swing":
                n = max(days, 200)
                start = datetime.now() - timedelta(days=int(n * 1.6) + 40)
                data = generate_universe_daily(cfg.universe + cfg.index_symbols, start, days=n)
                drivers = generate_drivers_daily(start, days=n)
                events = generate_events(cfg.universe, start, days=n)
            else:
                start = datetime.now() - timedelta(days=20)
                data = generate_universe(cfg.universe + cfg.index_symbols, start, days=days)
                drivers = generate_drivers(start, days=days)
                events = generate_events(cfg.universe, start, days=days)
            self._session_progress.update({"status": "starting", "stage": "Preparing strategy engine", "detail": f"Synthetic history ready for {len(data)} instruments; building strategy indicators", "percent": 35, "processed": len(data), "total": len(cfg.universe) + len(cfg.index_symbols), "updated_at": datetime.now().isoformat(timespec="seconds")})

            orch = LiveOrchestrator(cfg)
            seed = {s: df.iloc[:60] for s, df in data.items()}
            index_seed = {s: data[s].iloc[:60] for s in cfg.index_symbols if s in data}
            driver_seed = {s: df.iloc[:60] for s, df in drivers.items()}
            orch.prepare(history=seed, index_history=index_seed,
                         driver_history=driver_seed, events=events)
            self._orch = orch
            self._session_meta = {"active": True, "status": "running", "mode": "paper", "style": cfg.style,
                                  "data_feed": "sim",
                                  "started": datetime.now().isoformat(timespec="seconds")}
            self._session_starting = False
            replay_total = sum(max(0, len(df) - 60) for df in {**data, **drivers}.values())
            self._session_progress.update({"status": "running", "stage": "Offline replay running", "detail": f"Replaying {replay_total:,} bars across {len(data) + len(drivers)} instruments", "percent": 40, "processed": 0, "total": replay_total, "updated_at": datetime.now().isoformat(timespec="seconds")})

            def report_replay_progress(p):
                self._progress = p
                processed = int(replay_total * p)
                self._session_progress.update({"status": "running", "stage": "Offline replay running", "detail": f"Processed {processed:,} of {replay_total:,} bars", "percent": 40 + int(60 * p), "processed": processed, "total": replay_total, "updated_at": datetime.now().isoformat(timespec="seconds")})

            feeder = ReplayFeeder(
                orch.md, {**data, **drivers}, warmup=60, delay=speed,
                should_stop=lambda: self._stop_flag,
                on_progress=report_replay_progress,
            )
            feeder.run()
            orch.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Paper session failed")
            self._session_meta.update({"active": False, "status": "failed", "error": str(exc)})
            self._session_progress.update({"status": "failed", "stage": "Failed", "detail": str(exc), "updated_at": datetime.now().isoformat(timespec="seconds")})
        finally:
            self._session_meta["active"] = False
            self._session_starting = False
            if self._session_meta.get("status") != "failed":
                self._session_meta["status"] = "stopped"
                self._session_progress.update({"status": "stopped", "stage": "Stopped", "detail": "Paper session stopped or replay completed", "updated_at": datetime.now().isoformat(timespec="seconds")})

    def _start_live_data(self, mode: str) -> Dict[str, Any]:
        """Start Upstox live market data with paper or guarded live execution."""
        if not (os.getenv("UPSTOX_API_KEY") and os.getenv("UPSTOX_ACCESS_TOKEN")):
            return {"ok": False, "error": "Connect Upstox first: configure UPSTOX_API_KEY, UPSTOX_API_SECRET and UPSTOX_REDIRECT_URI, then use Setup → Connect Upstox."}
        cfg = self.load_app_config(mode)
        if mode == "live" and cfg.mode is not Mode.LIVE:
            return {"ok": False, "error": "Live orders are not armed. Keep ALLOW_LIVE=false until Upstox connection and paper testing are complete."}
        self._stop_flag = False
        self._progress = 0.0
        self._session_thread = threading.Thread(target=self._run_live_session,args=(cfg,mode),daemon=True)
        self._session_thread.start()
        return {"ok": True, "mode": mode, "data_feed": "live"}

    def _run_live_session(self, cfg, mode: str) -> None:
        from engine.orchestrator import LiveOrchestrator
        try:
            self._session_progress.update({"status": "starting", "stage": "Creating engine", "detail": "Initializing paper broker and market-data engine", "percent": 2, "updated_at": datetime.now().isoformat(timespec="seconds")})
            orch = LiveOrchestrator(cfg)
            orch.data_feed = "live"
            def report_progress(stage, percent, processed=0, total=0, detail=None):
                self._session_progress.update({"status": "starting", "stage": stage, "detail": detail or stage, "percent": int(percent), "processed": int(processed), "total": int(total), "updated_at": datetime.now().isoformat(timespec="seconds")})
            orch.progress_callback = report_progress
            summary = orch.prepare_live()
            self._orch = orch
            # Restore cumulative day risk after any engine restart.
            daily_trades = self._daily_order_ledger()
            risk_state = orch.pipeline.risk.state
            daily_realized = sum(float(t.get("net_pnl", 0) or 0) for t in daily_trades)
            risk_state.realized_pnl = daily_realized
            risk_state.trades_today = len(daily_trades)
            losses = 0
            for trade in daily_trades:
                losses = losses + 1 if float(trade.get("net_pnl", 0) or 0) < 0 else 0
            risk_state.consecutive_losses = losses
            risk_state.peak_equity = max(risk_state.starting_capital,
                                         risk_state.starting_capital + daily_realized)
            self._session_meta = {
                "active": True, "status": "running", "mode": mode, "style": cfg.style, "data_feed": "live",
                "summary": summary,
                "started": datetime.now().isoformat(timespec="seconds"),
            }
            self._session_starting = False
            self._session_progress.update({"status": "running", "stage": "Running", "detail": "Paper trading loop started; monitoring live Upstox quotes", "percent": 100, "updated_at": datetime.now().isoformat(timespec="seconds")})
            orch.run()  # blocks until close / stop; calls shutdown internally
        except Exception as exc:  # noqa: BLE001
            logger.exception("Live-data session failed")
            self._session_meta = {"active": False, "status": "failed", "error": str(exc)}
            self._session_progress.update({"status": "failed", "stage": "Failed", "detail": str(exc), "updated_at": datetime.now().isoformat(timespec="seconds")})
            # A failed paper startup must be retried by the daily scheduler.
            if mode == "paper":
                self._scheduler_state["last_started_date"] = None
                self._scheduler_state["last_error"] = str(exc)
                self._scheduler_state["retry_after"] = (datetime.now(self._scheduler_tz) + timedelta(seconds=60)).isoformat()
        finally:
            # A risk kill-switch ends today's session; never restart blindly
            # into a fresh in-memory risk state after a protective halt.
            risk_state = getattr(getattr(getattr(self, "_orch", None), "pipeline", None), "risk", None)
            if mode == "paper" and risk_state is not None and risk_state.state.halted:
                self._scheduler_state["last_started_date"] = datetime.now(self._scheduler_tz).date().isoformat()
                self._scheduler_state["last_error"] = risk_state.state.halt_reason
                self._scheduler_state["retry_after"] = None
            self._session_meta["active"] = False
            if self._session_meta.get("status") != "failed":
                self._session_meta["status"] = "stopped"
                self._session_progress.update({"status": "stopped", "stage": "Stopped", "detail": "Paper session stopped", "updated_at": datetime.now().isoformat(timespec="seconds")})
            self._session_starting = False

    def upstox_connection_status(self) -> Dict[str, Any]:
        """Return authenticated Upstox connection state without exposing credentials."""
        token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
        if not token:
            return {"connected": False, "message": "Upstox is not connected.", "auto_auth": self.upstox_auto_auth_status()}
        try:
            from broker.upstox_client import UpstoxBroker
            profile = UpstoxBroker(token).profile()
            user = profile.get("user_name") or profile.get("user_id")
            return {"connected": True, "user": user, "message": "Upstox is connected.", "auto_auth": self.upstox_auto_auth_status()}
        except Exception as exc:
            logger.warning("Upstox connection status check failed: %s", exc)
            return {"connected": False, "message": "Upstox is not connected. Automatic pre-market refresh will retry in its safe window.", "auto_auth": self.upstox_auto_auth_status()}

    def test_upstox(self) -> Dict[str, Any]:
        """Verify Upstox profile and quote connectivity without placing orders."""
        token=os.getenv("UPSTOX_ACCESS_TOKEN","")
        if not token: return {"ok":False,"error":"Upstox is not connected yet. Complete the OAuth setup first."}
        try:
            from broker.upstox_client import UpstoxBroker
            from data.instruments import InstrumentMaster
            cfg=self.load_app_config("paper")
            instruments=InstrumentMaster()
            instruments.load_from_upstox(cfg.universe[:5]+cfg.index_symbols)
            client=UpstoxBroker(token,instruments=instruments)
            profile=client.profile()
            samples={s:round(p,2) for s in cfg.universe[:5]+cfg.index_symbols if (p:=client.ltp(s)) is not None}
            return {"ok":True,"user":profile.get("user_name") or profile.get("user_id"),"ltps":samples}
        except Exception as exc:
            logger.exception("Upstox connection test failed")
            return {"ok":False,"error":str(exc)}

    def stop_session(self) -> Dict[str, Any]:
        self._stop_flag = True
        if self._orch is not None:
            try:
                self._orch.stop()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    # ==================================================================
    # Daily paper ledger (append-only order journals survive engine restarts)
    # ==================================================================
    def _daily_order_ledger(self, include_pre_reset: bool = False, all_days: bool = False) -> List[Dict[str, Any]]:
        day_key = datetime.now(self._scheduler_tz).strftime("%Y%m%d")
        completed: List[Dict[str, Any]] = []
        reset_path = _LOG_DIR / f"paper_reset_{day_key}.json"
        reset_epoch = 0.0
        try:
            if not include_pre_reset and reset_path.exists():
                reset_epoch = float(json.loads(reset_path.read_text()).get("reset_epoch", 0) or 0)
        except (OSError, ValueError, TypeError):
            logger.exception("Unable to read paper reset marker %s", reset_path)
        # Completed-trade CSVs are the authoritative source: unlike OPEN/CLOSE
        # order events, each row contains the immutable entry quantity, price,
        # gross P&L, charges and net P&L. This also survives session restarts.
        csv_paths = list(_LOG_DIR.rglob("trades_*.csv")) if all_days else list(_LOG_DIR.glob(f"trades_{day_key}_*.csv"))
        csv_fields = ["symbol", "side", "strategy", "quantity", "entry_price", "exit_price",
                      "entry_time", "exit_time", "stop_loss", "target", "exit_reason", "score",
                      "pnl", "charges", "net_pnl", "return_pct"]
        csv_completed: List[Dict[str, Any]] = []
        for csv_path in sorted(csv_paths):
            if csv_path.stem == "trades_backtest":
                continue
            try:
                with csv_path.open(newline="", encoding="utf-8") as fh:
                    raw_rows = list(csv.reader(fh))
                if not raw_rows:
                    continue
                has_header = "symbol" in [str(x).strip() for x in raw_rows[0]]
                fields = [str(x).strip() for x in raw_rows[0]] if has_header else csv_fields
                data_rows = raw_rows[1:] if has_header else raw_rows
                for values in data_rows:
                    if not values:
                        continue
                    row = dict(zip(fields, values))
                    try:
                        exit_dt = datetime.fromisoformat(str(row.get("exit_time") or ""))
                        entry_dt = datetime.fromisoformat(str(row.get("entry_time") or ""))
                        if not all_days and exit_dt.strftime("%Y%m%d") != day_key:
                            continue
                        if reset_epoch and not include_pre_reset:
                            compare_dt = exit_dt if exit_dt.tzinfo else exit_dt.replace(tzinfo=self._scheduler_tz)
                            if compare_dt.timestamp() < reset_epoch:
                                continue
                        qty = int(float(row.get("quantity") or 0))
                        entry_price = float(row.get("entry_price") or 0)
                        exit_price = float(row.get("exit_price") or 0)
                        gross = float(row.get("pnl") or 0)
                        charges = float(row.get("charges") or 0)
                        net_raw = row.get("net_pnl")
                        net = float(net_raw) if net_raw not in (None, "") else gross - charges
                    except (TypeError, ValueError, OverflowError):
                        continue
                    csv_completed.append({
                        "symbol": str(row.get("symbol") or ""),
                        "side": str(row.get("side") or "BUY").upper(),
                        "strategy": str(row.get("strategy") or ""),
                        "qty": qty, "entry": entry_price, "exit": exit_price,
                        "entry_time": str(row.get("entry_time") or ""),
                        "exit_time": str(row.get("exit_time") or ""),
                        "exit_reason": str(row.get("exit_reason") or ""),
                        "gross_pnl": round(gross, 2), "charges_est": round(charges, 2),
                        "net_pnl": round(net, 2),
                        "return_pct": float(row.get("return_pct") or 0),
                        "run_id": csv_path.stem.replace("trades_", "", 1),
                        "trade_date": entry_dt.strftime("%Y%m%d"),
                    })
            except OSError:
                logger.exception("Unable to read completed-trade CSV %s", csv_path)
        if csv_completed:
            csv_completed.sort(key=lambda row: row.get("exit_time", ""))
            return csv_completed

        # Fallback for legacy sessions that have order journals but no trade CSV.
        journal_paths = _LOG_DIR.glob("orders_*.jsonl") if all_days else _LOG_DIR.glob(f"orders_{day_key}_*.jsonl")
        # Archive only dated paper-session journals; exclude synthetic/backtest ledgers.
        journal_paths = [p for p in journal_paths if len(p.stem.split("_")) >= 3 and p.stem.split("_")[1].isdigit()]
        for path in sorted(journal_paths):
            open_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
            try:
                with path.open() as fh:
                    for line in fh:
                        try:
                            event = json.loads(line)
                        except (TypeError, ValueError):
                            continue
                        # Apply the paper reset to each journal event, not the
                        # file mtime: an old journal can be appended/touched later.
                        if reset_epoch and not include_pre_reset:
                            try:
                                event_dt = datetime.fromisoformat(str(event.get("ts") or ""))
                                if event_dt.tzinfo is None:
                                    event_dt = event_dt.replace(tzinfo=self._scheduler_tz)
                                if event_dt.timestamp() < reset_epoch:
                                    continue
                            except (TypeError, ValueError, OverflowError):
                                continue
                        symbol = str(event.get("symbol") or "")
                        if event.get("action") == "OPEN":
                            open_by_symbol.setdefault(symbol, []).append(event)
                        elif event.get("action") == "CLOSE":
                            queue = open_by_symbol.get(symbol) or []
                            entry = queue.pop(0) if queue else {}
                            qty = int(entry.get("qty", 0) or 0)
                            entry_price = float(entry.get("price", 0) or 0)
                            exit_price = float(event.get("price", 0) or 0)
                            side = str(entry.get("side", "BUY")).upper()
                            gross = ((exit_price - entry_price) if side != "SELL" else (entry_price - exit_price)) * qty
                            net = float(event.get("pnl", 0) or 0)
                            completed.append({
                                "symbol": symbol, "side": side,
                                "strategy": entry.get("strategy", ""),
                                "qty": qty,
                                "entry": entry_price,
                                "exit": exit_price,
                                "entry_time": entry.get("ts", ""),
                                "exit_time": event.get("ts", ""),
                                "exit_reason": event.get("reason", ""),
                                "gross_pnl": round(gross, 2),
                                "charges_est": round(max(0.0, gross - net), 2),
                                "net_pnl": net,
                                "return_pct": 0.0,
                                "run_id": path.stem.replace("orders_", ""),
                                "trade_date": path.stem.split("_")[1] if len(path.stem.split("_")) > 1 else "",
                            })
            except OSError:
                logger.exception("Unable to read daily paper order journal %s", path)
        completed.sort(key=lambda row: row.get("exit_time", ""))
        return completed

    # ==================================================================
    # Live state / feeds
    # ==================================================================
    def status(self) -> Dict[str, Any]:
        base = {
            "public_market_knowledge": self._public_knowledge.status(),
            "session": {**self._session_meta, "starting": self._session_starting},
            "session_progress": dict(self._session_progress),
            "scheduler": {**self._scheduler_state,
                          "running": bool(self._scheduler_thread and self._scheduler_thread.is_alive()),
                          "timezone": "Asia/Kolkata"},
            "progress": round(self._progress, 3),
            "backtest": {"running": self._bt_running, "has_result": self._bt_result is not None},
        }
        daily_trades = self._daily_order_ledger()
        daily_gross = round(sum(float(t.get("gross_pnl", 0) or 0) for t in daily_trades), 2)
        daily_charges = round(sum(float(t.get("charges_est", 0) or 0) for t in daily_trades), 2)
        daily_realized = round(sum(float(t.get("net_pnl", 0) or 0) for t in daily_trades), 2)
        daily_cfg = self.load_app_config("paper")
        daily_loss_limit_pct = float(daily_cfg.risk.max_daily_loss_pct)
        daily_loss_limit = float(daily_cfg.capital) * daily_loss_limit_pct / 100.0
        daily_loss_halt_reason = (
            f"Daily net loss ₹{abs(daily_realized):.2f} >= ₹{daily_loss_limit:.2f} ({daily_loss_limit_pct:.2f}%)"
            if daily_realized <= -daily_loss_limit else None
        )
        day_key = datetime.now(self._scheduler_tz).strftime("%Y%m%d")
        reset_path = _LOG_DIR / f"paper_reset_{day_key}.json"
        reset_epoch = 0.0
        try:
            if reset_path.exists():
                reset_epoch = float(json.loads(reset_path.read_text()).get("reset_epoch", 0) or 0)
        except (OSError, ValueError, TypeError):
            logger.exception("Unable to read paper reset marker %s", reset_path)
        daily_sessions = sum(1 for p in _LOG_DIR.glob(f"decisions_{day_key}_*.jsonl")
                             if not reset_epoch or p.stat().st_mtime >= reset_epoch)
        base.update({
            "daily_realized_pnl": daily_realized,
            "gross_pnl": daily_gross,
            "estimated_charges": daily_charges,
            "net_pnl": daily_realized,
            "daily_trades_count": len(daily_trades),
            "daily_session_count": daily_sessions,
            "daily_loss_limit": round(daily_loss_limit, 2),
            "daily_loss_limit_pct": daily_loss_limit_pct,
            "daily_loss_halt_reason": daily_loss_halt_reason,
            "realized_pnl": daily_realized,
            "trades_count": len(daily_trades),
        })
        orch = self._orch
        if orch is None:
            base.update({"equity": None, "positions": [], "kill_switch": daily_loss_halt_reason})
            return base
        try:
            positions = orch.pipeline.positions.open_positions()
            prices = orch._prices()  # noqa: SLF001 - internal read for status
            realized = orch.pipeline.risk.state.realized_pnl
            snap = orch.portfolio.snapshot(positions, prices, realized)
            base.update({
                "equity": round(orch.cfg.capital + daily_realized + snap.unrealized_pnl, 2),
                "cash": round(orch.cfg.capital + daily_realized + snap.unrealized_pnl - snap.gross_exposure, 2),
                "realized_pnl": daily_realized,
                "unrealized_pnl": snap.unrealized_pnl,
                "open_risk": snap.open_risk,
                "positions": [_position_json(p, prices.get(p.symbol, p.current_price))
                              for p in positions],
                "trades_count": len(daily_trades),
                "daily_realized_pnl": daily_realized,
                "daily_trades_count": len(daily_trades),
                "daily_session_count": daily_sessions,
                "kill_switch": (orch.pipeline.risk.state.halt_reason if orch.pipeline.risk.state.halted else daily_loss_halt_reason),
                "run_id": orch.journal.run_id,
                "data": orch.data_status(),
                "strategy_diagnostics": {k: dict(v) for k, v in orch.pipeline.strategy_diagnostics.items()},
                "runtime_diagnostics": dict(orch.pipeline.runtime_diagnostics),
            })
        except Exception as exc:  # noqa: BLE001
            base["status_error"] = str(exc)
        return base

    def trades(self) -> List[Dict[str, Any]]:
        return self._daily_order_ledger()

    def trade_history(self) -> List[Dict[str, Any]]:
        # Show every symbol from every dated paper-session journal.
        return self._daily_order_ledger(include_pre_reset=True, all_days=True)

    def decisions(self, limit: int = 60) -> List[Dict[str, Any]]:
        orch = self._orch
        if orch is None:
            return []
        path = _LOG_DIR / f"decisions_{orch.journal.run_id}.jsonl"
        return _tail_jsonl(path, limit)

    def live_scanner(self) -> List[Dict[str, Any]]:
        """Latest per-stock strategy evaluation for the configured universe."""
        orch = self._orch
        if orch is None:
            cfg = self.load_app_config("paper")
            progress = dict(self._session_progress)
            detail = str(progress.get("detail") or "Waiting for paper session startup")
            return [{
                "symbol": symbol, "price": None, "signal": "—", "status": "LOADING",
                "strategy": "—", "score": None, "reason": detail,
                "timestamp": None,
            } for symbol in cfg.universe]
        path = _LOG_DIR / f"decisions_{orch.journal.run_id}.jsonl"
        latest: Dict[str, Dict[str, Any]] = {}
        for row in _tail_jsonl(path, 6000):
            symbol = str(row.get("symbol") or "").upper()
            if not symbol:
                continue
            previous = latest.get(symbol)
            score = float(row.get("final_score") or 0)
            prev_score = float((previous or {}).get("final_score") or 0)
            row_ts = str(row.get("ts") or "")
            prev_ts = str((previous or {}).get("ts") or "")
            if previous is None or row_ts > prev_ts or (row_ts == prev_ts and score > prev_score):
                latest[symbol] = row
        prices = orch._prices()
        out = []
        for symbol in orch.cfg.universe:
            row = latest.get(str(symbol).upper(), {})
            signal = str(row.get("base_signal") or "—").upper()
            allowed = bool(row.get("trade_allowed"))
            if not row:
                status = "WAITING"
            elif allowed:
                status = "BUY READY" if signal == "BUY" else "SELL READY"
            elif signal in ("BUY", "SELL"):
                status = "BLOCKED"
            else:
                status = "NO SIGNAL"
            reasons = row.get("rejection_reasons") or []
            out.append({
                "symbol": symbol,
                "price": prices.get(symbol),
                "signal": signal,
                "status": status,
                "strategy": row.get("strategy") or "—",
                "score": row.get("final_score"),
                "reason": "; ".join(str(x) for x in reasons) if reasons else ("Trade allowed by filters" if allowed else "No qualifying signal yet"),
                "timestamp": row.get("ts"),
            })
        return out


    def intelligence(self) -> Dict[str, Any]:
        """Dashboard-ready diagnostics and realized strategy performance."""
        orch = self._orch
        decision_rows = self.decisions(limit=6000) if orch else []
        strategy_names = list((getattr(getattr(orch, "cfg", None), "strategies", {}) or {}).keys()) if orch else []
        decision_stats: Dict[str, Dict[str, Any]] = {}
        for name in strategy_names:
            decision_stats[name] = {"evaluated": 0, "buy_signals": 0, "sell_signals": 0,
                                    "allowed": 0, "rejected": 0}
        for row in decision_rows:
            name = str(row.get("strategy") or "unknown")
            stat = decision_stats.setdefault(name, {"evaluated": 0, "buy_signals": 0,
                "sell_signals": 0, "allowed": 0, "rejected": 0})
            stat["evaluated"] += 1
            signal = str(row.get("base_signal") or "").upper()
            if signal == "BUY":
                stat["buy_signals"] += 1
            elif signal == "SELL":
                stat["sell_signals"] += 1
            if row.get("trade_allowed"):
                stat["allowed"] += 1
            else:
                stat["rejected"] += 1

        trades = self._daily_order_ledger()
        pnl_stats: Dict[str, Dict[str, Any]] = {}
        for trade in trades:
            name = str(trade.get("strategy") or "unknown")
            stat = pnl_stats.setdefault(name, {"trades": 0, "wins": 0, "losses": 0,
                                                "gross_pnl": 0.0, "estimated_charges": 0.0,
                                                "net_pnl": 0.0, "gross_profit": 0.0,
                                                "gross_loss": 0.0})
            pnl = float(trade.get("net_pnl") or 0)
            stat["trades"] += 1
            stat["gross_pnl"] += float(trade.get("gross_pnl") or 0)
            stat["estimated_charges"] += float(trade.get("charges_est") or 0)
            stat["net_pnl"] += pnl
            if pnl > 0:
                stat["wins"] += 1
                stat["gross_profit"] += pnl
            elif pnl < 0:
                stat["losses"] += 1
                stat["gross_loss"] += abs(pnl)

        strategies = []
        for name in sorted(set(decision_stats) | set(pnl_stats)):
            d = decision_stats.get(name, {})
            p = pnl_stats.get(name, {})
            count = int(p.get("trades", 0))
            gp = float(p.get("gross_profit", 0))
            gl = float(p.get("gross_loss", 0))
            strategies.append({
                "strategy": name, **d, "trades": count,
                "wins": int(p.get("wins", 0)), "losses": int(p.get("losses", 0)),
                "gross_pnl": round(float(p.get("gross_pnl", 0)), 2),
                "estimated_charges": round(float(p.get("estimated_charges", 0)), 2),
                "net_pnl": round(float(p.get("net_pnl", 0)), 2),
                "win_rate": round(100 * int(p.get("wins", 0)) / count, 1) if count else None,
                "profit_factor": round(gp / gl, 2) if gl else (None if not gp else "∞"),
            })

        status = self.status()
        runtime = status.get("runtime_diagnostics") or {}
        data = status.get("data") or {}
        evaluated = int(runtime.get("symbols_evaluated") or 0)
        blocked = int(runtime.get("time_blocked") or 0)
        scanner = self.live_scanner() if orch else []
        opportunities = [r for r in scanner if r.get("status") in ("BUY READY", "SELL READY")]
        opportunities.sort(key=lambda r: float(r.get("score") or 0), reverse=True)
        return {
            "decision_log_rows": len(decision_rows),
            "decision_evaluations": sum(v["evaluated"] for v in decision_stats.values()),
            "evaluated_symbols": evaluated,
            "time_blocked": blocked,
            "other_runtime_evaluations": max(0, evaluated - blocked),
            "time_window_closed": bool(blocked and evaluated and blocked >= evaluated),
            "strategies": strategies,
            "opportunities": opportunities[:20],
            "feed": {
                "connected": bool(data.get("ws_connected")),
                "priced_symbols": int(data.get("symbols_with_prices") or 0),
                "registered_symbols": int(data.get("registered_symbols") or 0),
                "ticks": int(data.get("live_ticks_received") or 0),
                "last_tick_at": data.get("last_live_tick_at"),
                "last_tick_symbol": data.get("last_live_tick_symbol"),
                "unmapped_rows": int(data.get("unmapped_quote_rows") or 0),
            },
            "closed_trades": len(trades),
            "net_pnl": round(sum(float(t.get("net_pnl") or 0) for t in trades), 2),
        }

    def events(self, limit: int = 100) -> List[Dict[str, Any]]:
        orch = self._orch
        store = getattr(getattr(orch, "pipeline", None), "event_store", None) if orch else None
        if store is None:
            return []
        out = [e.to_row() for e in store.all_events()[:limit]]
        return out

    # ==================================================================
    # Upstox OAuth
    # ==================================================================
    def upstox_login_url(self) -> Dict[str, Any]:
        try:
            import secrets
            from broker.auth_upstox import authorization_url
            self._oauth_state=secrets.token_urlsafe(32)
            return {"ok":True,"url":authorization_url(self._oauth_state)}
        except Exception as exc:
            return {"ok":False,"error":str(exc)}

    def upstox_oauth_callback(self, code: str, state: str) -> Dict[str, Any]:
        try:
            from broker.auth_upstox import exchange_code
            data=exchange_code(code,self._oauth_state,state)
            token=data["access_token"]
            _write_env_var(_ROOT/".env","UPSTOX_ACCESS_TOKEN",token)
            os.environ["UPSTOX_ACCESS_TOKEN"]=token
            self._oauth_state=None
            return {"ok":True,"message":"Upstox connected successfully. Access token saved on the application server."}
        except Exception as exc:
            logger.exception("Upstox OAuth callback failed")
            return {"ok":False,"error":str(exc)}



# ======================================================================
# helpers
# ======================================================================
def _deep_merge(base: Dict, patch: Dict) -> Dict:
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _strategy_styles(name: str) -> List[str]:
    from strategies import STRATEGY_REGISTRY
    cls = STRATEGY_REGISTRY.get(name)
    return list(cls.styles) if cls else ["intraday"]


def _position_json(p, price: float) -> Dict[str, Any]:
    return {
        "symbol": p.symbol, "side": p.side.value, "qty": p.quantity,
        "entry": round(p.entry_price, 2), "stop": round(p.effective_stop, 2),
        "target": round(p.target, 2), "price": round(price, 2),
        "strategy": p.strategy, "unrealized": round(p.unrealized_pnl(price), 2),
    }


def _trade_json(t) -> Dict[str, Any]:
    return {
        "symbol": t.symbol, "side": t.side.value, "strategy": t.strategy,
        "qty": t.quantity, "entry": round(t.entry_price, 2), "exit": round(t.exit_price, 2),
        "entry_time": t.entry_time.isoformat(timespec="minutes"),
        "exit_time": t.exit_time.isoformat(timespec="minutes"),
        "exit_reason": t.exit_reason.value, "net_pnl": round(t.net_pnl, 2),
        "return_pct": round(t.return_pct, 2),
    }


def _tail_jsonl(path: Path, limit: int) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text().splitlines()[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    out.reverse()  # newest first
    return out


def _write_env_var(env_path: Path, key: str, value: str) -> None:
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    found = False
    for i, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            found = True
            break
    if not found:
        lines.append(f"{key}={value}")
    env_path.write_text("\n".join(lines) + "\n")
