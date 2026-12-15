"""Event-driven backtester.

Replays historical bars in strict chronological order across the whole universe,
feeding each freshly-closed bar through the *same* TradingPipeline used live.
Fills go through the PaperBroker so slippage/charges are modelled. This shared
code path is what makes backtest results trustworthy as a live proxy.

Realism features:
  * Indian session timing (bars outside 09:15-15:30 ignored).
  * Look-ahead safe: strategies only ever see bars up to and including "now".
  * Brokerage + STT + statutory charges via ChargesModel.
  * Slippage via PaperBroker.
  * End-of-day square-off for MIS.
  * Walk-forward split helper for out-of-sample validation.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd

from analytics.charges import ChargesModel
from analytics.journal import TradeJournal
from analytics.reporter import (compute_metrics, by_strategy, print_report,
                                write_equity_curve, PerfMetrics)
from broker.paper_broker import PaperBroker
from config.settings import AppConfig
from data.instruments import InstrumentMaster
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
from utils.market_calendar import MARKET_CLOSE, MARKET_OPEN, is_trading_day
from utils.types import ExitReason

logger = get_logger("backtest")


class Backtester:
    def __init__(self, cfg: AppConfig, instruments: Optional[InstrumentMaster] = None):
        self.cfg = cfg
        self.instruments = instruments or InstrumentMaster()
        if not self.instruments.symbols():
            self.instruments.load_defaults(cfg.universe + cfg.index_symbols)

    # ------------------------------------------------------------------
    def run(
        self,
        data: Dict[str, pd.DataFrame],
        index_data: Optional[Dict[str, pd.DataFrame]] = None,
        warmup_bars: int = 60,
        driver_data: Optional[Dict[str, pd.DataFrame]] = None,
        events: Optional[List] = None,
        progress_callback=None,
        cancel_check=None,
    ) -> Tuple[PerfMetrics, Dict[str, PerfMetrics]]:
        index_data = index_data or {}
        broker = PaperBroker(self.cfg.capital, slippage_pct=self.cfg.risk.max_slippage_pct / 3)
        journal = TradeJournal(run_id="backtest")
        pipeline = self._build_pipeline(broker, journal, index_data, driver_data, events)

        # Build the master chronological timeline from all symbols.
        timeline = self._build_timeline(data)
        logger.info("Backtest timeline: %d bar-events across %d symbols.",
                    len(timeline), len(data))
        total_events = len(timeline)
        if progress_callback:
            progress_callback(32, "Simulating strategy", f"Built timeline: {total_events:,} bar-events across {len(data)} symbols.", 0, total_events)

        prev_closes = self._daily_prev_close(data)
        # Precompute each symbol's final bar per session. The old implementation
        # filtered the entire symbol frame on every event to detect square-off,
        # turning this check into a major O(events × bars) cost.
        last_bar_timestamps = {
            symbol: set(frame.groupby(frame.index.normalize()).tail(1).index)
            for symbol, frame in data.items()
        }
        # Timeline is chronological, so each symbol's cursor advances monotonically.
        # iloc prefix slices avoid repeated timestamp label lookups in the hot loop.
        bar_cursors = {symbol: -1 for symbol in data}

        for event_no, (ts, symbol) in enumerate(timeline, start=1):
            if cancel_check and cancel_check():
                raise InterruptedError("Backtest cancelled")
            if progress_callback and (event_no == 1 or event_no % max(1, total_events // 100) == 0 or event_no == total_events):
                pct = 32 + int(62 * event_no / max(1, total_events))
                progress_callback(pct, "Simulating strategy", f"Processing {symbol} · {ts}", event_no, total_events)
            df = data[symbol]
            bar_cursors[symbol] += 1
            if not self._in_session(ts):
                continue
            window = df.iloc[:bar_cursors[symbol] + 1]
            if len(window) < warmup_bars:
                continue

            broker.on_price(symbol, float(window["close"].iloc[-1]))
            ctx = self._make_context(symbol, ts, window, index_data, prev_closes)
            pipeline.on_bar(symbol, ctx, broker.available_margin(), api_healthy=True)

            # End-of-day square-off applies to intraday only; swing carries over.
            if self.cfg.intraday and ts in last_bar_timestamps[symbol]:
                prices = {s: float(data[s].loc[:ts]["close"].iloc[-1])
                          for s in data if ts in data[s].index}
                pipeline.force_flatten_all(prices, ts, ExitReason.SQUARE_OFF)

        metrics = compute_metrics(pipeline.trades, self.cfg.capital)
        strat_metrics = by_strategy(pipeline.trades)
        write_equity_curve(metrics, journal.run_id)
        print_report(metrics, strat_metrics)
        # Stash for callers (e.g. the web UI) that want trades + equity too.
        self.last_trades = list(pipeline.trades)
        self.last_metrics = metrics
        self.last_strategy_metrics = strat_metrics
        self.last_strategy_diagnostics = {k: dict(v) for k, v in pipeline.strategy_diagnostics.items()}
        return metrics, strat_metrics

    # ------------------------------------------------------------------
    def walk_forward(
        self,
        data: Dict[str, pd.DataFrame],
        index_data: Optional[Dict[str, pd.DataFrame]] = None,
        folds: int = 4,
    ) -> List[PerfMetrics]:
        """Split the period into N sequential out-of-sample folds and report each.

        This does NOT optimise parameters (that would invite overfitting); it
        simply validates stability of the *fixed* config across regimes. Wire a
        parameter search around it only with strict OOS discipline.
        """
        results: List[PerfMetrics] = []
        # Use the longest symbol series to define fold boundaries.
        anchor = max(data.values(), key=len)
        idx = anchor.index
        fold_size = len(idx) // folds
        for f in range(folds):
            start = idx[f * fold_size]
            end = idx[min((f + 1) * fold_size - 1, len(idx) - 1)]
            sliced = {s: df.loc[start:end] for s, df in data.items()}
            logger.info("Walk-forward fold %d: %s -> %s", f + 1, start, end)
            metrics, _ = self.run(sliced, index_data)
            results.append(metrics)
        return results

    # ------------------------------------------------------------------
    def _build_pipeline(self, broker: PaperBroker, journal: TradeJournal,
                        index_data: Optional[Dict[str, pd.DataFrame]] = None,
                        driver_data: Optional[Dict[str, pd.DataFrame]] = None,
                        events: Optional[List] = None) -> TradingPipeline:
        strategies = build_strategies(self.cfg.strategies, self.cfg.style)
        scorer = SignalScorer(
            weights=self.cfg.scoring.weights or None,
            min_score=self.cfg.scoring.min_score_to_trade,
            min_rr=self.cfg.risk.min_risk_reward,
        )
        risk = RiskManager(self.cfg)
        execution = ExecutionEngine(broker, self.cfg.execution, self.instruments)
        positions = build_position_manager(self.cfg)

        # Intermarket source = index frames + driver frames, sliced by time so
        # the backtest never peeks ahead.
        driver_frames: Dict[str, pd.DataFrame] = {}
        driver_frames.update(index_data or {})
        driver_frames.update(driver_data or {})
        source = FrameIntermarketSource(driver_frames) if driver_frames else None
        bundle = build_intelligence(
            self.cfg, intermarket_source=source, preload_events=events,
            persist_events=True,
        )

        return TradingPipeline(
            self.cfg, strategies, scorer, risk, execution, positions,
            self.instruments, journal, ChargesModel(),
            **bundle.pipeline_kwargs,
        )

    @staticmethod
    def _build_timeline(data: Dict[str, pd.DataFrame]) -> List[Tuple[datetime, str]]:
        events: List[Tuple[datetime, str]] = []
        for symbol, df in data.items():
            for ts in df.index:
                events.append((ts.to_pydatetime(), symbol))
        events.sort(key=lambda e: e[0])
        return events

    @staticmethod
    def _in_session(ts: datetime) -> bool:
        return is_trading_day(ts.date()) and MARKET_OPEN <= ts.time() < MARKET_CLOSE

    @staticmethod
    def _is_last_bar_of_day(df: pd.DataFrame, ts) -> bool:
        day = df[df.index.normalize() == pd.Timestamp(ts).normalize()]
        return len(day) > 0 and day.index[-1] == ts

    @staticmethod
    def _daily_prev_close(data: Dict[str, pd.DataFrame]) -> Dict[str, Dict]:
        """Map symbol -> {date: previous session close} for gap logic."""
        out: Dict[str, Dict] = {}
        for symbol, df in data.items():
            daily = df["close"].groupby(df.index.normalize()).last()
            prev = daily.shift(1)
            out[symbol] = {d.date(): v for d, v in prev.items()}
        return out

    def _make_context(self, symbol, ts, window, index_data, prev_closes) -> StrategyContext:
        idx_frames = {}
        for name, idf in index_data.items():
            end_pos = int(idf.index.searchsorted(ts, side="right"))
            if end_pos:
                idx_frames[name] = idf.iloc[:end_pos]
        prev_close = prev_closes.get(symbol, {}).get(ts.date())
        meta = {}
        return StrategyContext(
            symbol=symbol, now=ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts,
            df=window, index_frames=idx_frames, prev_close=prev_close, meta=meta,
        )
