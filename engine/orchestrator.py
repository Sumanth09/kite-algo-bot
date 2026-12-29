"""Live / paper orchestrator.

Wires the market-data engine, broker, and pipeline together and runs the
session loop:

  start-up  -> session checks, load instruments, seed history, subscribe ticks
  on_bar    -> pipeline evaluation (signal -> score -> risk -> order)
  heartbeat -> kill-switch checks, portfolio snapshot, square-off timing
  shutdown  -> flatten, final report

In paper mode the broker is a PaperBroker fed by the same tick stream, so no
real orders are placed. Live mode requires the config live-guard to have armed
(mode=live AND ALLOW_LIVE=true AND valid credentials).
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Dict, List, Optional

import pandas as pd

from alerts.notifier import Notifier
from analytics.charges import ChargesModel
from analytics.journal import TradeJournal
from analytics.portfolio import PortfolioMonitor
from analytics.reporter import by_strategy, compute_metrics, print_report
from broker.base import BrokerBase
from broker.paper_broker import PaperBroker
from config.settings import AppConfig
from data.instruments import InstrumentMaster
from data.market_data import MarketDataEngine
from engine.pipeline import TradingPipeline
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager, build_position_manager
from intelligence.factory import build_intelligence
from intelligence.intermarket.connectors import FrameIntermarketSource
from risk.risk_manager import RiskManager
from signals.scoring import SignalScorer
from strategies import build_strategies
from strategies.base import StrategyContext
from utils.logger import get_logger
from utils.market_calendar import (MARKET_CLOSE, is_market_open, is_square_off_time,
                                   is_trading_day)
from utils.types import ExitReason, Mode

logger = get_logger("orchestrator")


class LiveOrchestrator:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.instruments = InstrumentMaster()
        self.notifier = Notifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
        self.journal = TradeJournal()
        self.portfolio = PortfolioMonitor(cfg.capital)
        self._prev_close: Dict[str, float] = {}
        self._running = False
        self._lock = threading.Lock()
        self._driver_symbols: List[str] = []
        self._driver_source: Optional[FrameIntermarketSource] = None
        self._event_intel = None
        self._last_event_refresh = 0.0
        # "replay" = offline synthetic ticks; "live" = real Upstox quote feed.
        # Independent of the execution broker, so paper-on-live-data is possible.
        self.data_feed: str = "live" if cfg.mode is Mode.LIVE else "replay"
        self._data_client = None
        # Quote polling is asynchronous. Allow a startup grace period and use
        # poll freshness rather than the legacy websocket-connected flag.
        self._live_feed_started_at = time.monotonic()
        self._live_feed_stale_seconds = 120.0
        self._feed_unhealthy_since = None
        self._last_feed_restart_at = 0.0
        # A single failed broker profile probe is transient until proven
        # otherwise. Pause entries immediately; require 60s sustained failure
        # before the broker-health kill switch is allowed to liquidate.
        self._broker_health_failed_since = None
        self._broker_health_failure_logged = False
        self._broker_health_grace_seconds = 60.0

        self.broker: BrokerBase = self._build_broker()
        self.md = MarketDataEngine(cfg.bar_interval, self.instruments)
        self.pipeline = self._build_pipeline()

    # ------------------------------------------------------------------
    def data_client(self):
        """An Upstox-backed client used purely for live DATA (ticks/history/LTP).

        Reuses the execution broker when it is already a UpstoxBroker (live-orders
        mode); otherwise builds a data-only UpstoxBroker from the same credentials
        (paper-on-live-data). Requires a valid Upstox session — NOT ALLOW_LIVE,
        since it never places orders.
        """
        from broker.upstox_client import UpstoxBroker
        if isinstance(self.broker, UpstoxBroker):
            return self.broker
        if self._data_client is None:
            self._data_client = UpstoxBroker(
                self.cfg.upstox_access_token, instruments=self.instruments,
                per_second=self.cfg.execution.max_orders_per_second,
                per_day=self.cfg.execution.max_orders_per_day,
            )
        return self._data_client

    # ------------------------------------------------------------------
    def _build_broker(self) -> BrokerBase:
        if self.cfg.mode is Mode.LIVE:
            from broker.upstox_client import UpstoxBroker
            logger.warning("Constructing LIVE Upstox broker.")
            return UpstoxBroker(
                self.cfg.upstox_access_token, instruments=self.instruments,
                per_second=self.cfg.execution.max_orders_per_second,
                per_day=self.cfg.execution.max_orders_per_day,
                retries=self.cfg.execution.order_retry,
            )
        return PaperBroker(self.cfg.capital, slippage_pct=self.cfg.risk.max_slippage_pct / 3)

    def _build_pipeline(self) -> TradingPipeline:
        strategies = build_strategies(self.cfg.strategies, self.cfg.style)
        scorer = SignalScorer(
            weights=self.cfg.scoring.weights or None,
            min_score=self.cfg.scoring.min_score_to_trade,
            min_rr=self.cfg.risk.min_risk_reward,
        )
        risk = RiskManager(self.cfg)
        execution = ExecutionEngine(self.broker, self.cfg.execution, self.instruments)
        positions = build_position_manager(self.cfg)
        logger.info("Loaded %d strategies: %s",
                    len(strategies), ", ".join(s.name for s in strategies))
        return TradingPipeline(
            self.cfg, strategies, scorer, risk, execution, positions,
            self.instruments, self.journal, ChargesModel(), self.notifier,
        )

    # ------------------------------------------------------------------
    def prepare(self, history: Optional[Dict[str, pd.DataFrame]] = None,
                index_history: Optional[Dict[str, pd.DataFrame]] = None,
                driver_history: Optional[Dict[str, pd.DataFrame]] = None,
                events: Optional[List] = None,
                progress_callback=None) -> None:
        """Load instruments, seed history, register symbols, build intelligence."""
        report = progress_callback or (lambda *args, **kwargs: None)
        symbols = self.cfg.universe + self.cfg.index_symbols
        driver_history = driver_history or {}
        extra_drivers = [d for d in driver_history if d not in symbols]
        if not self.instruments.symbols():
            self.instruments.load_defaults(symbols + extra_drivers)

        report("Registering market-data symbols", 98, 0, len(symbols) + len(extra_drivers),
               "Preparing candle aggregators and mapping instrument tokens")
        self.md.register_symbols(symbols + extra_drivers)
        history = history or {}
        seed_items = list({**history, **(index_history or {}), **driver_history}.items())
        seed_total = len(seed_items)
        for index, (sym, df) in enumerate(seed_items, start=1):
            report(f"Seeding historical candles: {sym}",
                   98 + min(1, int(index / max(1, seed_total) * 1)),
                   index, seed_total,
                   f"Loading cached candles for {sym} ({index}/{seed_total}); {len(df)} rows")
            self.md.seed_history(sym, df)
            if not df.empty:
                daily = df["close"].groupby(df.index.normalize()).last()
                if len(daily) >= 1:
                    self._prev_close[sym] = float(daily.iloc[-1])
        self._index_history = index_history or {}
        self._driver_symbols = list(self.cfg.index_symbols) + extra_drivers

        report("Building market intelligence", 99, 0, 3,
               "Creating event, intermarket and market-context engines")
        seed_frames = {**(index_history or {}), **driver_history}
        self._driver_source = FrameIntermarketSource(seed_frames)
        bundle = build_intelligence(
            self.cfg, intermarket_source=self._driver_source, preload_events=events,
            persist_events=True,
        )
        report("Attaching strategy intelligence", 99, 2, 3,
               "Connecting scoring, risk and context components to the strategy pipeline")
        self.pipeline.attach_intelligence(bundle)
        self._event_intel = bundle.event_intel

        report("Finalizing market-data callbacks", 99, 3, 3,
               "Registering completed-candle, driver-update and paper-fill handlers")
        self.md.on_bar(self._handle_bar)
        self.md.on_bar(self._update_driver_source)
        if isinstance(self.broker, PaperBroker):
            self.md.on_tick(self.broker.on_price)

    def prepare_live(self, lookback_days: int = 5) -> Dict[str, int]:
        """Wire up REAL Upstox data: instruments, history seed, intelligence.

        Used for both 'paper on live data' (PaperBroker) and 'live orders'
        (UpstoxBroker). Fetches instrument keys for NSE instruments,
        seeds indicator history, and resolves the intermarket driver map. Returns
        a small summary the UI can display.
        """
        from datetime import timedelta
        from data.historical import UpstoxHistorical, load_universe

        self.data_feed = "live"
        dc = self.data_client()
        symbols = self.cfg.universe + self.cfg.index_symbols
        progress = getattr(self, "progress_callback", lambda *args, **kwargs: None)
        progress("Loading Upstox instruments", 5, 0, len(symbols), "Resolving NSE instrument keys for the configured universe")
        self.instruments.load_from_upstox(symbols)
        resolved_drivers = self.instruments.load_drivers_from_upstox(self.cfg.intermarket.upstox_symbol_map)

        hist = UpstoxHistorical(self.cfg.upstox_access_token, self.instruments)
        now = datetime.now()
        # Daily style needs more calendar history than intraday.
        span = 400 if not self.cfg.intraday else lookback_days
        start = now - timedelta(days=span)
        interval = self.cfg.bar_interval
        def load_group(group_name, names, base_percent, span_percent):
            result = {}
            total = len(names)
            for index, symbol in enumerate(names, start=1):
                progress(f"Loading {group_name}: {symbol}", base_percent + int(span_percent * index / max(1, total)), index, total, f"Fetching historical candles for {symbol} ({index}/{total})")
                result[symbol] = hist.load(symbol, start, now, interval)
            return result
        history = load_group("universe history", self.cfg.universe, 8, 72)
        index_history = load_group("index history", self.cfg.index_symbols, 82, 8)
        driver_history = load_group("market-driver history", resolved_drivers, 91, 5)

        # Keep every real Upstox candle fetched for indicator warm-up so it can
        # also be reused by later historical backtests without another API call.
        from data.history_store import HistoricalDataStore
        history_store = HistoricalDataStore()
        frames_to_save = {**history, **index_history, **driver_history}
        save_total = len(frames_to_save)
        progress("Saving historical data", 91, 0, save_total,
                 f"Writing {save_total} symbol datasets to the reusable SQLite cache")
        def report_saved(index, total, symbol, candles):
            # `percent` is overall startup progress; also expose this stage's
            # own completion so the UI never compares 91% with 8/502 ambiguously.
            pct = 91 + int(5 * index / max(1, total))
            stage_pct = int(100 * index / max(1, total))
            progress(f"Saving historical data: {symbol}", pct, index, total,
                     f"Saved {symbol}: {candles} candles · Save stage {stage_pct}% ({index}/{total} symbols)")
        saved_candles = history_store.save_frames(
            frames_to_save, interval, "upstox", progress_callback=report_saved
        )
        logger.info("Historical cache updated: %d candles across %d symbols.",
                    saved_candles, save_total)

        progress("Building strategy pipeline", 97, 0, 1,
                 "Preparing indicators, risk controls and market intelligence")
        self.prepare(history=history, index_history=index_history, driver_history=driver_history,
                     events=None, progress_callback=progress)
        summary = {
            "instruments": len(self.instruments.symbols()),
            "universe": len(history), "indices": len(index_history),
            "drivers_resolved": len(driver_history),
        }
        logger.info("prepare_live: %s", summary)
        return summary

    def _update_driver_source(self, symbol: str, bar: dict) -> None:
        """Push the latest driver/index frame into the intermarket source."""
        if symbol in self._driver_symbols and self._driver_source is not None:
            frame = self.md.get_frame(symbol)
            if not frame.empty:
                self._driver_source.update(symbol, frame)

    def _maybe_refresh_events(self) -> None:
        """Periodically pull fresh events from live connectors (NSE/CSV)."""
        if self._event_intel is None or not self._event_intel.connectors:
            return
        interval = max(30, self.cfg.events.refresh_seconds)
        if time.monotonic() - self._last_event_refresh < interval:
            return
        self._last_event_refresh = time.monotonic()
        try:
            added = self._event_intel.refresh(self.cfg.universe)
            if added:
                self.notifier.send(f"{added} new market event(s) ingested.")
        except Exception as exc:  # noqa: BLE001
            logger.warning("event refresh failed: %s", exc)

    # ------------------------------------------------------------------
    def _recover_stale_live_feed(self) -> None:
        """Recycle a persistently disconnected Upstox quote poller.

        A transient failed quote cycle only pauses fresh entries. If the feed
        stays disconnected, restart its polling thread so the session can recover
        without a manual application restart. Existing positions are preserved.
        """
        if self.data_feed != "live":
            return
        now = time.monotonic()
        if bool(getattr(self.md, "connected", False)):
            self._feed_unhealthy_since = None
            return
        if self._feed_unhealthy_since is None:
            self._feed_unhealthy_since = now
            return
        if now - self._feed_unhealthy_since < 30.0:
            return
        if now - self._last_feed_restart_at < 60.0:
            return
        logger.warning("Upstox market-data feed disconnected for %.0fs; restarting quote polling.",
                       now - self._feed_unhealthy_since)
        try:
            self.md.stop()
            self.md.start_live(self.cfg.upstox_access_token)
            self._live_feed_started_at = now
            self._last_feed_restart_at = now
            self._feed_unhealthy_since = None
        except Exception:
            self._last_feed_restart_at = now
            self._feed_unhealthy_since = now
            logger.exception("Automatic Upstox market-data feed restart failed")

    # ------------------------------------------------------------------
    def _live_feed_healthy(self) -> bool:
        """Treat live quote polling as healthy while its last cycle is fresh.

        `md.connected` is a legacy websocket flag and can briefly flap when one
        REST polling cycle fails. A single missed cycle must not liquidate paper
        positions or permanently halt the session.
        """
        if self.data_feed != "live":
            return True
        last_poll_mono = getattr(self.md, "last_poll_monotonic", None)
        if last_poll_mono is None:
            return time.monotonic() - self._live_feed_started_at <= self._live_feed_stale_seconds
        age = time.monotonic() - float(last_poll_mono)
        # A completed HTTP poll with zero successful batches is not a healthy feed.
        healthy = (bool(getattr(self.md, "connected", False))
                   and 0.0 <= age <= self._live_feed_stale_seconds)
        if not healthy and not getattr(self, "_feed_stale_logged", False):
            logger.warning("Live market-data feed stale for %.1fs; pausing new entries without force-liquidating paper positions.", age)
            self._feed_stale_logged = True
        elif healthy and getattr(self, "_feed_stale_logged", False):
            logger.info("Live market-data feed recovered; new-entry evaluation resumed.")
            self._feed_stale_logged = False
        return healthy

    def _broker_health_state(self):
        """Return (ready_for_new_entries, safe_from_transient_kill_switch)."""
        if self.broker.healthy():
            if self._broker_health_failed_since is not None:
                logger.info("Broker/API health recovered; entry gate reopened.")
            self._broker_health_failed_since = None
            self._broker_health_failure_logged = False
            return True, True

        now = time.monotonic()
        if self._broker_health_failed_since is None:
            self._broker_health_failed_since = now
        elapsed = now - self._broker_health_failed_since
        if not self._broker_health_failure_logged:
            reason = getattr(self.broker, "last_health_error", None) or "health endpoint unavailable"
            logger.warning("Broker/API health probe failed (%s); pausing new entries and allowing %.0fs recovery grace.",
                           reason, self._broker_health_grace_seconds)
            self._broker_health_failure_logged = True
        # A persistent outage beyond the grace window activates the existing
        # broker/API kill switch. Portfolio loss/drawdown switches are unaffected.
        return False, elapsed < self._broker_health_grace_seconds

    # ------------------------------------------------------------------
    def _handle_bar(self, symbol: str, bar: dict) -> None:
        with self._lock:
            now = bar["timestamp"] if isinstance(bar["timestamp"], datetime) else datetime.now()
            if symbol in self.cfg.index_symbols or symbol in self._driver_symbols:
                return  # indices/drivers are context only, not traded directly
            df = self.md.get_frame(symbol)
            if df.empty:
                return
            index_frames = {name: self.md.get_frame(name)
                            for name in self.cfg.index_symbols}
            index_frames = {k: v for k, v in index_frames.items() if not v.empty}
            ctx = StrategyContext(
                symbol=symbol, now=now, df=df, index_frames=index_frames,
                prev_close=self._prev_close.get(symbol),
            )
            margin = self.broker.available_margin()
            # Keep broker/API health separate from quote-feed freshness.
            # A stale feed pauses new entries; it must not force-close paper positions.
            broker_ready, broker_kill_grace_ok = self._broker_health_state()
            feed_healthy = self._live_feed_healthy()
            self.pipeline.on_bar(symbol, ctx, margin,
                                 api_healthy=broker_kill_grace_ok,
                                 feed_healthy=(feed_healthy and broker_ready))

    # ------------------------------------------------------------------
    def run(self, poll_seconds: float = 5.0) -> None:
        """Start the session and block until close. Live/paper only."""
        if self.cfg.mode is Mode.BACKTEST:
            raise RuntimeError("Use Backtester for backtest mode.")
        if not is_trading_day(datetime.now().date()):
            logger.warning("Not a trading day — exiting.")
            return

        self._running = True
        feed = "LIVE Upstox feed" if self.data_feed == "live" else "replay"
        self.notifier.send(f"Session start ({self.cfg.mode.value} · {feed}). "
                           f"Universe={len(self.cfg.universe)} symbols.")
        # Start the real websocket whenever the data feed is live — this is what
        # makes 'paper on live data' (PaperBroker + real ticks) work.
        if self.data_feed == "live":
            self._live_feed_started_at = time.monotonic()
            self.md.start_live(self.cfg.upstox_access_token)

        try:
            self._session_loop(poll_seconds)
        finally:
            self.shutdown()

    def _session_loop(self, poll_seconds: float) -> None:
        while self._running:
            now = datetime.now()
            if now.time() >= MARKET_CLOSE:
                logger.info("Market closed — ending session.")
                break

            self._maybe_refresh_events()

            open_pnl = self.pipeline.positions.total_unrealized(self._prices())
            self._recover_stale_live_feed()
            feed_healthy = self._live_feed_healthy()
            # Feed staleness pauses new entries; the kill switch handles broker
            # failures and portfolio limits, not a temporary quote-feed gap.
            _, broker_kill_grace_ok = self._broker_health_state()
            halt = self.pipeline.risk.check_kill_switches(
                open_pnl, broker_kill_grace_ok
            )
            if halt:
                self.journal.record_risk_event("kill_switch", halt)
                if self.cfg.mode is Mode.PAPER:
                    self.journal.record_order({"action": "KILL_SWITCH", "symbol": "*", "reason": str(halt)})
                self.notifier.send(f"KILL SWITCH: {halt}", level="ERROR")
                self._flatten_all(ExitReason.KILL_SWITCH)
                break

            paper_square_off = (
                self.cfg.mode is Mode.PAPER
                and now.time() >= datetime.strptime(self.cfg.session.square_off_time, "%H:%M").time()
            )
            if self.cfg.intraday and (
                paper_square_off
                or (self.cfg.mode is not Mode.PAPER and is_square_off_time(now, self.cfg.execution.product.value))
            ):
                logger.info("Square-off time reached.")
                self._flatten_all(ExitReason.SQUARE_OFF)
                break

            snap = self.portfolio.snapshot(
                self.pipeline.positions.open_positions(),
                self._prices(),
                self.pipeline.risk.state.realized_pnl,
            )
            logger.info("HB equity=%.0f open=%d uPnL=%.0f rPnL=%.0f risk=%.0f",
                        snap.equity, snap.open_positions, snap.unrealized_pnl,
                        snap.realized_pnl, snap.open_risk)
            time.sleep(poll_seconds)

    # ------------------------------------------------------------------
    def _prices(self) -> Dict[str, float]:
        out = {}
        for sym in self.cfg.universe:
            px = self.md.last_price(sym)
            if px is not None:
                out[sym] = px
        return out

    def data_status(self) -> Dict[str, object]:
        """Live-feed health for the dashboard: connection + sample LTPs."""
        ltps = {}
        for sym in (self.cfg.universe + self.cfg.index_symbols)[:8]:
            px = self.md.last_price(sym)
            if px is not None:
                ltps[sym] = round(px, 2)
        return {
            "data_feed": self.data_feed,
            "ws_connected": bool(self.md.connected) if self.data_feed == "live" else None,
            "drivers": self._driver_symbols,
            "ltps": ltps,
            "symbols_with_prices": len(self._prices()),
            "registered_symbols": len(self.cfg.universe),
            "bar_interval": self.cfg.bar_interval,
            "live_ticks_received": self.md.live_ticks_received,
            "last_poll_rows": self.md.last_poll_rows,
            "last_poll_at": self.md.last_poll_at,
            "last_live_tick_at": self.md.last_live_tick_at,
            "last_live_tick_symbol": self.md.last_live_tick_symbol,
            "unmapped_quote_rows": self.md.unmapped_quote_rows,
        }

    def _flatten_all(self, reason: ExitReason) -> None:
        positions = self.pipeline.positions.open_positions()
        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        # Match the timezone convention of the position's entry timestamp.
        # Older journals mixed naive IST entries with UTC-naive shutdown exits.
        if positions and positions[0].entry_time.tzinfo is None:
            now = now.replace(tzinfo=None)
        elif positions and positions[0].entry_time.tzinfo is not None:
            now = now.astimezone(positions[0].entry_time.tzinfo)
        self.pipeline.force_flatten_all(self._prices(), now, reason)

    def stop(self) -> None:
        self._running = False

    def shutdown(self) -> None:
        self._running = False
        self.md.stop()
        # Intraday flattens on shutdown; swing positions are meant to carry over,
        # so we leave them open (they persist in the broker/positions book).
        if self.cfg.intraday and self.pipeline.positions.open_positions():
            self._flatten_all(ExitReason.SQUARE_OFF)
        elif self.pipeline.positions.open_positions():
            logger.info("Swing mode: leaving %d position(s) open across sessions.",
                        len(self.pipeline.positions.open_positions()))
        metrics = compute_metrics(self.pipeline.trades, self.cfg.capital)
        print_report(metrics, by_strategy(self.pipeline.trades))
        self.notifier.send(
            f"Session end. Trades={metrics.trades} netPnL={metrics.net_pnl:.0f} "
            f"win%={metrics.win_rate:.0f}"
        )
