"""Universe screener — rank the best trade suggestions across a whole index.

Instead of hand-picking a watchlist, point the screener at a universe (e.g. the
Nifty 100). It evaluates the *latest bar* of every symbol through the exact same
strategy -> score -> event/intermarket -> decision funnel the live bot uses, then
returns the highest-conviction ideas ranked by ``final_signal_score``.

Two buckets are returned:
  * ``suggestions`` — decisions that pass every gate (tradeable right now),
  * ``watchlist``   — the best *blocked* setups (close, but a gate vetoed them),
so you can see both what to trade and what to watch.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

import pandas as pd

from analytics.charges import ChargesModel
from analytics.journal import TradeJournal
from broker.paper_broker import PaperBroker
from config.settings import AppConfig
from data.instruments import InstrumentMaster
from engine.pipeline import TradingPipeline
from execution.execution_engine import ExecutionEngine
from execution.position_manager import build_position_manager
from intelligence.factory import build_intelligence
from intelligence.intermarket.connectors import FrameIntermarketSource
from risk.risk_manager import RiskManager
from signals.scoring import SignalScorer
from strategies import build_strategies
from strategies.base import StrategyContext
from utils.logger import get_logger

logger = get_logger("screener")


@dataclass
class ScanResult:
    generated_at: str
    style: str
    scanned: int
    suggestions: List[Dict]
    watchlist: List[Dict]


class Screener:
    def __init__(self, cfg: AppConfig, instruments: Optional[InstrumentMaster] = None):
        self.cfg = cfg
        self.instruments = instruments or InstrumentMaster()
        if not self.instruments.symbols():
            self.instruments.load_defaults(cfg.universe + cfg.index_symbols)

    # ------------------------------------------------------------------
    def scan(
        self,
        data: Dict[str, pd.DataFrame],
        index_data: Optional[Dict[str, pd.DataFrame]] = None,
        driver_data: Optional[Dict[str, pd.DataFrame]] = None,
        events: Optional[List] = None,
        top_n: int = 15,
        watch_n: int = 10,
        min_history: int = 60,
    ) -> ScanResult:
        index_data = index_data or {}
        pipeline = self._build_pipeline(index_data, driver_data, events)

        prev_close = self._prev_close(data)
        suggestions: List[Dict] = []
        watch: List[Dict] = []
        scanned = 0

        for symbol, df in data.items():
            if df is None or len(df) < min_history:
                continue
            scanned += 1
            ts = df.index[-1]
            ctx = StrategyContext(
                symbol=symbol,
                now=ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts,
                df=df,
                index_frames={k: v for k, v in index_data.items() if not v.empty},
                prev_close=prev_close.get(symbol),
            )
            try:
                decisions = pipeline.scan_symbol(symbol, ctx)
            except Exception as exc:  # noqa: BLE001
                logger.debug("scan failed for %s: %s", symbol, exc)
                continue
            for d in decisions:
                row = self._to_row(d)
                (suggestions if d.trade_allowed else watch).append(row)

        suggestions.sort(key=lambda r: r["final_score"], reverse=True)
        watch.sort(key=lambda r: r["final_score"], reverse=True)
        # One idea per symbol (keep the highest-scoring strategy per symbol).
        suggestions = self._dedupe_by_symbol(suggestions)[:top_n]
        watch = self._dedupe_by_symbol(watch)[:watch_n]

        logger.info("Screener scanned %d symbols -> %d suggestions, %d watch.",
                    scanned, len(suggestions), len(watch))
        return ScanResult(
            generated_at=datetime.now().isoformat(timespec="seconds"),
            style=self.cfg.style, scanned=scanned,
            suggestions=suggestions, watchlist=watch,
        )

    # ------------------------------------------------------------------
    def _build_pipeline(self, index_data, driver_data, events) -> TradingPipeline:
        broker = PaperBroker(self.cfg.capital)
        journal = TradeJournal(run_id="screener")
        strategies = build_strategies(self.cfg.strategies, self.cfg.style)
        scorer = SignalScorer(
            weights=self.cfg.scoring.weights or None,
            min_score=self.cfg.scoring.min_score_to_trade,
            min_rr=self.cfg.risk.min_risk_reward,
        )
        risk = RiskManager(self.cfg)
        execution = ExecutionEngine(broker, self.cfg.execution, self.instruments)
        positions = build_position_manager(self.cfg)

        driver_frames: Dict[str, pd.DataFrame] = {}
        driver_frames.update(index_data or {})
        driver_frames.update(driver_data or {})
        source = FrameIntermarketSource(driver_frames) if driver_frames else None
        bundle = build_intelligence(
            self.cfg, intermarket_source=source, preload_events=events,
            persist_events=False,
        )
        return TradingPipeline(
            self.cfg, strategies, scorer, risk, execution, positions,
            self.instruments, journal, ChargesModel(), **bundle.pipeline_kwargs,
        )

    @staticmethod
    def _to_row(d) -> Dict:
        sig = d.signal
        return {
            "symbol": d.symbol,
            "side": d.base_signal.value if d.base_signal else None,
            "strategy": d.strategy_name,
            "final_score": round(d.final_signal_score, 1),
            "scores": d.scores.as_dict(),
            "entry": round(sig.entry_price, 2) if sig else None,
            "stop": round(sig.stop_loss, 2) if sig else None,
            "target": round(sig.target, 2) if sig else None,
            "rr": round(sig.risk_reward, 2) if sig else None,
            "reason": sig.reason if sig else "",
            "rejection_reasons": d.rejection_reasons,
        }

    @staticmethod
    def _dedupe_by_symbol(rows: List[Dict]) -> List[Dict]:
        seen = set()
        out = []
        for r in rows:  # rows already sorted by score desc
            if r["symbol"] in seen:
                continue
            seen.add(r["symbol"])
            out.append(r)
        return out

    @staticmethod
    def _prev_close(data: Dict[str, pd.DataFrame]) -> Dict[str, float]:
        out = {}
        for sym, df in data.items():
            daily = df["close"].groupby(df.index.normalize()).last()
            if len(daily) >= 2:
                out[sym] = float(daily.iloc[-2])
        return out
