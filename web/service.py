"""BotService — the backend the web dashboard drives.

Wraps the existing engine (config, backtester, orchestrator, intelligence) so the
UI can: edit setup, run backtests, start/stop a paced paper session with live
state, view decisions/trades/positions/events, and handle the Kite login flow.

Design notes:
  * Config edits are held as in-memory *overrides* applied on top of the YAML
    file, so config.yaml is never clobbered unless the user explicitly saves.
  * Long tasks (backtest, paper replay) run in daemon threads; the UI polls
    ``status()``.
  * Only one live/paper session runs at a time (guarded).
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from config.settings import AppConfig, load_config
from utils.logger import get_logger
from utils.types import Mode

logger = get_logger("web_service")

_ROOT = Path(__file__).resolve().parent.parent
_LOG_DIR = _ROOT / "logs"


class BotService:
    def __init__(self, config_path: str = "config/config.yaml"):
        self.config_path = str((_ROOT / config_path) if not os.path.isabs(config_path) else config_path)
        self.overrides: Dict[str, Any] = {}
        self._lock = threading.Lock()

        # session state
        self._orch = None
        self._session_thread: Optional[threading.Thread] = None
        self._stop_flag = False
        self._session_meta: Dict[str, Any] = {"active": False}
        self._progress = 0.0

        # backtest state
        self._bt_thread: Optional[threading.Thread] = None
        self._bt_running = False
        self._bt_result: Optional[Dict[str, Any]] = None
        self._bt_error: Optional[str] = None

        # screener state
        self._scan_thread: Optional[threading.Thread] = None
        self._scan_running = False
        self._scan_result: Optional[Dict[str, Any]] = None
        self._scan_error: Optional[str] = None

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
        from data.universe import preset_names
        merged["_universe_presets"] = preset_names()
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
        if self.overrides.get("universe_preset"):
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
    # Backtest
    # ==================================================================
    def start_backtest(self, style: Optional[str] = None, days: int = 60,
                       walkforward: bool = False, folds: int = 4) -> Dict[str, Any]:
        if self._bt_running:
            return {"ok": False, "error": "A backtest is already running."}
        if style:
            self.overrides["style"] = style
        self._bt_running = True
        self._bt_result = None
        self._bt_error = None
        self._bt_thread = threading.Thread(
            target=self._run_backtest, args=(days, walkforward, folds), daemon=True
        )
        self._bt_thread.start()
        return {"ok": True}

    def _run_backtest(self, days: int, walkforward: bool, folds: int) -> None:
        try:
            from backtest.backtester import Backtester
            from data.synthetic import (generate_drivers, generate_drivers_daily,
                                        generate_universe, generate_universe_daily)
            from intelligence.events.synthetic import generate_events

            cfg = self.load_app_config("backtest")
            symbols = cfg.universe + cfg.index_symbols
            if cfg.style == "swing":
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

            index_data = {s: data.pop(s) for s in list(cfg.index_symbols) if s in data}
            bt = Backtester(cfg)
            metrics, strat = bt.run(data, index_data, driver_data=drivers, events=events)
            self._bt_result = {
                "style": cfg.style,
                "metrics": metrics.as_dict(),
                "equity_curve": metrics.equity_curve,
                "by_strategy": {k: v.as_dict() for k, v in strat.items()},
                "trades": [_trade_json(t) for t in bt.last_trades],
                "finished_at": datetime.now().isoformat(timespec="seconds"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.exception("Backtest failed")
            self._bt_error = str(exc)
        finally:
            self._bt_running = False

    def backtest_status(self) -> Dict[str, Any]:
        return {
            "running": self._bt_running,
            "error": self._bt_error,
            "result": self._bt_result,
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

        ``data_feed``: "sim" (synthetic replay) or "live" (real Kite websocket).
        ``mode``: "paper" (PaperBroker, no real orders) or "live" (KiteBroker).
        Combinations:
          paper + sim   -> offline demo
          paper + live  -> real market data, simulated fills (safe live testing)
          live  + live  -> real data + real orders (guarded)
          live  + sim   -> rejected (nonsensical)
        """
        with self._lock:
            if self._session_meta.get("active"):
                return {"ok": False, "error": "A session is already running."}
            if style:
                self.overrides["style"] = style
            if data_feed == "live":
                return self._start_live_data(mode)
            if mode == "live":
                return {"ok": False, "error": "Live orders require the live Kite data feed."}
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

            orch = LiveOrchestrator(cfg)
            seed = {s: df.iloc[:60] for s, df in data.items()}
            index_seed = {s: data[s].iloc[:60] for s in cfg.index_symbols if s in data}
            driver_seed = {s: df.iloc[:60] for s, df in drivers.items()}
            orch.prepare(history=seed, index_history=index_seed,
                         driver_history=driver_seed, events=events)
            self._orch = orch
            self._session_meta = {"active": True, "mode": "paper", "style": cfg.style,
                                  "data_feed": "sim",
                                  "started": datetime.now().isoformat(timespec="seconds")}

            feeder = ReplayFeeder(
                orch.md, {**data, **drivers}, warmup=60, delay=speed,
                should_stop=lambda: self._stop_flag,
                on_progress=lambda p: setattr(self, "_progress", p),
            )
            feeder.run()
            orch.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Paper session failed")
            self._session_meta["error"] = str(exc)
        finally:
            self._session_meta["active"] = False

    def _start_live_data(self, mode: str) -> Dict[str, Any]:
        """Start a session on the REAL Kite data feed.

        ``mode='paper'`` -> real ticks, PaperBroker fills (no real orders).
        ``mode='live'``  -> real ticks + real orders (requires the live-arm guard).
        Both need a valid Kite session (api_key + access token).
        """
        if not (os.getenv("KITE_API_KEY") and os.getenv("KITE_ACCESS_TOKEN")):
            return {"ok": False, "error": "Live data needs a Kite session — set "
                    "KITE_API_KEY in .env and generate today's access token "
                    "(Setup → Zerodha login)."}
        try:
            import kiteconnect  # noqa: F401
        except ImportError:
            return {"ok": False, "error": "kiteconnect not installed (pip install kiteconnect)."}

        cfg = self.load_app_config(mode)
        if mode == "live" and cfg.mode is not Mode.LIVE:
            return {"ok": False, "error": "Live orders not armed: set mode=live in "
                    "config, ALLOW_LIVE=true in .env, and valid credentials."}
        self._stop_flag = False
        self._progress = 0.0
        self._session_thread = threading.Thread(
            target=self._run_live_session, args=(cfg, mode), daemon=True
        )
        self._session_thread.start()
        return {"ok": True, "mode": mode, "data_feed": "live"}

    def _run_live_session(self, cfg, mode: str) -> None:
        from engine.orchestrator import LiveOrchestrator
        try:
            orch = LiveOrchestrator(cfg)
            orch.data_feed = "live"
            summary = orch.prepare_live()
            self._orch = orch
            self._session_meta = {
                "active": True, "mode": mode, "style": cfg.style, "data_feed": "live",
                "summary": summary,
                "started": datetime.now().isoformat(timespec="seconds"),
            }
            orch.run()  # blocks until close / stop; calls shutdown internally
        except Exception as exc:  # noqa: BLE001
            logger.exception("Live-data session failed")
            self._session_meta = {"active": False, "error": str(exc)}
        finally:
            self._session_meta["active"] = False

    def test_kite(self) -> Dict[str, Any]:
        """Verify Kite connectivity and return a few live LTPs (no orders)."""
        api_key = os.getenv("KITE_API_KEY", "")
        token = os.getenv("KITE_ACCESS_TOKEN", "")
        if not (api_key and token):
            return {"ok": False, "error": "Set KITE_API_KEY and generate an access token first."}
        try:
            from kiteconnect import KiteConnect
        except ImportError:
            return {"ok": False, "error": "kiteconnect not installed (pip install kiteconnect)."}
        try:
            kite = KiteConnect(api_key=api_key)
            kite.set_access_token(token)
            profile = kite.profile()
            cfg = self.load_app_config("paper")
            keys = [f"NSE:{s}" for s in (cfg.universe[:5] + cfg.index_symbols)]
            ltp = kite.ltp(keys)
            samples = {k.split(":", 1)[-1]: round(v["last_price"], 2) for k, v in ltp.items()}
            return {"ok": True, "user": profile.get("user_name") or profile.get("user_id"),
                    "ltps": samples}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def stop_session(self) -> Dict[str, Any]:
        self._stop_flag = True
        if self._orch is not None:
            try:
                self._orch.stop()
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True}

    # ==================================================================
    # Live state / feeds
    # ==================================================================
    def status(self) -> Dict[str, Any]:
        base = {
            "session": self._session_meta,
            "progress": round(self._progress, 3),
            "backtest": {"running": self._bt_running, "has_result": self._bt_result is not None},
        }
        orch = self._orch
        if orch is None:
            base.update({"equity": None, "positions": [], "kill_switch": None})
            return base
        try:
            positions = orch.pipeline.positions.open_positions()
            prices = orch._prices()  # noqa: SLF001 - internal read for status
            realized = orch.pipeline.risk.state.realized_pnl
            snap = orch.portfolio.snapshot(positions, prices, realized)
            base.update({
                "equity": snap.equity,
                "cash": snap.cash,
                "realized_pnl": snap.realized_pnl,
                "unrealized_pnl": snap.unrealized_pnl,
                "open_risk": snap.open_risk,
                "positions": [_position_json(p, prices.get(p.symbol, p.current_price))
                              for p in positions],
                "trades_count": len(orch.pipeline.trades),
                "kill_switch": orch.pipeline.risk.state.halt_reason if orch.pipeline.risk.state.halted else None,
                "run_id": orch.journal.run_id,
                "data": orch.data_status(),
            })
        except Exception as exc:  # noqa: BLE001
            base["status_error"] = str(exc)
        return base

    def trades(self) -> List[Dict[str, Any]]:
        orch = self._orch
        if orch is None:
            return []
        return [_trade_json(t) for t in orch.pipeline.trades]

    def decisions(self, limit: int = 60) -> List[Dict[str, Any]]:
        orch = self._orch
        if orch is None:
            return []
        path = _LOG_DIR / f"decisions_{orch.journal.run_id}.jsonl"
        return _tail_jsonl(path, limit)

    def events(self, limit: int = 100) -> List[Dict[str, Any]]:
        orch = self._orch
        store = getattr(getattr(orch, "pipeline", None), "event_store", None) if orch else None
        if store is None:
            return []
        out = [e.to_row() for e in store.all_events()[:limit]]
        return out

    # ==================================================================
    # Kite auth
    # ==================================================================
    def kite_login_url(self) -> Dict[str, Any]:
        api_key = os.getenv("KITE_API_KEY", "")
        if not api_key:
            return {"ok": False, "error": "Set KITE_API_KEY in .env first."}
        try:
            from kiteconnect import KiteConnect
            return {"ok": True, "url": KiteConnect(api_key=api_key).login_url()}
        except ImportError:
            return {"ok": False, "error": "kiteconnect not installed (pip install kiteconnect)."}

    def kite_exchange_token(self, request_token: str) -> Dict[str, Any]:
        api_key = os.getenv("KITE_API_KEY", "")
        api_secret = os.getenv("KITE_API_SECRET", "")
        if not (api_key and api_secret):
            return {"ok": False, "error": "Set KITE_API_KEY and KITE_API_SECRET in .env."}
        try:
            from kiteconnect import KiteConnect
            kite = KiteConnect(api_key=api_key)
            data = kite.generate_session(request_token.strip(), api_secret=api_secret)
            token = data["access_token"]
            _write_env_var(_ROOT / ".env", "KITE_ACCESS_TOKEN", token)
            os.environ["KITE_ACCESS_TOKEN"] = token
            return {"ok": True, "message": "Access token saved to .env."}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}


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
