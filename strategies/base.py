"""Strategy base class and the context object strategies evaluate against.

Design goals:
  * Identical code path in backtest / paper / live — a strategy only ever sees a
    ``StrategyContext`` (a snapshot of completed bars up to "now").
  * Strategies emit a ``Signal`` with entry/stop/target and a ``features`` dict
    the scoring engine grades. They do NOT size positions or place orders.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from utils.logger import get_logger
from utils.types import Signal


@dataclass
class StrategyContext:
    """Everything a strategy needs to decide, at a single point in time."""

    symbol: str
    now: datetime
    df: pd.DataFrame                      # completed OHLCV bars, ascending
    index_frames: Dict[str, pd.DataFrame] = field(default_factory=dict)
    prev_close: Optional[float] = None    # yesterday's close (gap logic)
    meta: Dict[str, float] = field(default_factory=dict)
    # Intelligence-layer inputs (attached by the pipeline before evaluation).
    # Kept optional so backtests/tests that don't use them still work.
    market_context: Optional[Any] = None  # intelligence.context.MarketContext
    events: List[Any] = field(default_factory=list)  # active MarketEvent list

    @property
    def last(self) -> pd.Series:
        return self.df.iloc[-1]

    @property
    def price(self) -> float:
        return float(self.df["close"].iloc[-1])

    def has_bars(self, n: int) -> bool:
        return len(self.df) >= n

    def index_frame(self, name: str) -> Optional[pd.DataFrame]:
        return self.index_frames.get(name)


class Strategy(ABC):
    """Base class for all rule-based strategies."""

    name: str = "base"
    #: Regimes the strategy is designed for — documentation + optional gating.
    regime: str = "any"
    #: Trading styles this strategy is valid for: "intraday" and/or "swing".
    styles: tuple = ("intraday",)
    #: Minimum completed bars before the strategy can evaluate.
    min_bars: int = 20
    #: Set True on strategies designed to trade *around* events (they may be
    #: exempted from event blackout vetoes). Overridable via the ``event_driven``
    #: param. Base strategies are not event-driven.
    event_driven: bool = False

    def __init__(self, params: Optional[Dict] = None):
        self.params = params or {}
        self.log = get_logger(f"strat.{self.name}")

    def enabled_now(self, ctx: StrategyContext) -> bool:
        """Cheap gate before the (possibly heavier) signal computation."""
        return ctx.has_bars(self.min_bars)

    @abstractmethod
    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        """Return a Signal, or None if no valid setup on this bar."""

    # ---- intelligence enhancement switches (per-strategy, config-driven) ----
    def use_events(self) -> bool:
        """Whether event scores feed this strategy's final score (config switch)."""
        return bool(self.params.get("use_events", True))

    def use_intermarket(self) -> bool:
        """Whether intermarket confirmation feeds this strategy's final score."""
        return bool(self.params.get("use_intermarket", True))

    def is_event_driven(self) -> bool:
        return bool(self.params.get("event_driven", self.event_driven))

    # ---- helpers shared by subclasses ----
    def _p(self, key: str, default):
        return self.params.get(key, default)

    @staticmethod
    def _rr_ok(signal: Signal, min_rr: float) -> bool:
        return signal.risk_reward >= min_rr
