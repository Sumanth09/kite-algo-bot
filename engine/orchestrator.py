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
                events: Optional[List] = None) -> None:
        """Load instruments, seed history, register symbols, build intelligence."""
        symbols = self.cfg.universe + self.cfg.index_symbols
        driver_history = driver_history or {}
        # Non-index driver symbols we also want live bars for (e.g. USDINR).
        extra_drivers = [d for d in driver_history if d not in symbols]
        # Live instrument tokens are loaded in prepare_live(); here we only
        # provide the offline fallback so paper/backtest work without Upstox.
        if not self.instruments.symbols():
            self.instruments.load_defaults(symbols + extra_drivers)

        self.md.register_symbols(symbols + extra_drivers)
        history = history or {}
        for sym, df in {**history, **driver_history}.items():
            self.md.seed_history(sym, df)
            if not df.empty:
                daily = df["close"].groupby(df.index.normalize()).last()
                if len(daily) >= 1:
                    self._prev_close[sym] = float(daily.iloc[-1])
        self._index_history = index_history or {}
        self._driver_symbols = list(self.cfg.index_symbols) + extra_drivers

        # ---- Intelligence layer ----
        seed_frames = {**(index_history or {}), **driver_history}
        self._driver_source = FrameIntermarketSource(seed_frames)
        bundle = build_intelligence(
            self.cfg, intermarket_source=self._driver_source, preload_events=events,
            persist_events=True,
        )
        self.pipeline.attach_intelligence(bundle)
        self._event_intel = bundle.event_intel

        # The pipeline drives off completed bars.
        self.md.on_bar(self._handle_bar)
        # Keep the intermarket source fresh as driver bars complete.
        self.md.on_bar(self._update_driver_source)
        # Feed the paper broker with live ticks so its fills track the market.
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
        self.instruments.load_from_upstox(symbols)
        resolved_drivers = self.instruments.load_drivers_from_upstox(self.cfg.intermarket.upstox_symbol_map)

        hist = UpstoxHistorical(self.cfg.upstox_access_token, self.instruments)
        now = datetime.now()
        # Daily style needs more calendar history than intraday.
        span = 400 if not self.cfg.intraday else lookback_days
        start = now - timedelta(days=span)
        interval = self.cfg.bar_interval
        history = load_universe(hist, self.cfg.universe, start, now, interval)
        index_history = load_universe(hist, self.cfg.index_symbols, start, now, interval)
        driver_history = load_universe(hist, resolved_drivers, start, now, interval)

        # Keep every real Upstox candle fetched for indicator warm-up so it can
        # also be reused by later historical backtests without another API call.
        from data.history_store import HistoricalDataStore
        history_store = HistoricalDataStore()
        for frame_group in (history, index_history, driver_history):
            for symbol, frame in frame_group.items():
                history_store.save_frame(symbol, interval, frame, "upstox")

        self.prepare(history=history, index_history=index_history,
                     driver_history=driver_history, events=None) 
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
            # On a live feed, a dropped websocket flips the API kill switch;
            # on replay there is no socket so connectivity is implicit.
            healthy = self.broker.healthy() and (
                self.md.connected or self.data_feed != "live"
            )
            self.pipeline.on_bar(symbol, ctx, margin, api_healthy=healthy)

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
            halt = self.pipeline.risk.check_kill_switches(open_pnl, self.broker.healthy())
            if halt:
                self.journal.record_risk_event("kill_switch", halt)
                self.notifier.send(f"KILL SWITCH: {halt}", level="ERROR")
                self._flatten_all(ExitReason.KILL_SWITCH)
                break

            if self.cfg.intraday and is_square_off_time(now, self.cfg.execution.product.value):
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
        }

    def _flatten_all(self, reason: ExitReason) -> None:
        self.pipeline.force_flatten_all(self._prices(), datetime.now(), reason)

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
