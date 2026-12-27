"""Core dataclasses and enums shared across the whole system.

Keeping these framework-agnostic (no pandas / no broker imports) lets every
module — strategies, risk, execution, backtest — speak the same language.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, date
from enum import Enum
from typing import Any, Dict, List, Optional


class Side(str, Enum):
    """Direction of a trade / order."""

    BUY = "BUY"
    SELL = "SELL"

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY

    @property
    def sign(self) -> int:
        """+1 for long, -1 for short. Handy for P&L math."""
        return 1 if self is Side.BUY else -1


class ProductType(str, Enum):
    """Zerodha product types."""

    MIS = "MIS"   # Intraday, auto square-off, higher leverage
    CNC = "CNC"   # Delivery (equity)
    NRML = "NRML"  # Overnight F&O / carry-forward


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"       # Stop-loss limit
    SLM = "SL-M"    # Stop-loss market


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    COMPLETE = "COMPLETE"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


class Mode(str, Enum):
    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE = "live"


class ExitReason(str, Enum):
    TARGET = "target"
    STOP_LOSS = "stop_loss"
    TRAILING_STOP = "trailing_stop"
    TIME_STOP = "time_stop"
    INVALIDATION = "invalidation"
    SQUARE_OFF = "square_off"
    KILL_SWITCH = "kill_switch"
    MANUAL = "manual"


@dataclass
class Candle:
    """A single OHLCV bar."""

    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Signal:
    """A trade proposal emitted by a strategy, before risk/scoring.

    Position size is *not* set by the strategy — the RiskManager owns sizing.
    """

    symbol: str
    side: Side
    strategy: str
    entry_price: float
    stop_loss: float
    target: float
    timestamp: datetime
    reason: str = ""
    # Raw feature values used by the scoring engine (0..1 where possible).
    features: Dict[str, float] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)
    # Filled in downstream:
    score: float = 0.0
    quantity: int = 0

    @property
    def risk_per_unit(self) -> float:
        """Absolute price distance between entry and stop."""
        return abs(self.entry_price - self.stop_loss)

    @property
    def reward_per_unit(self) -> float:
        return abs(self.target - self.entry_price)

    @property
    def risk_reward(self) -> float:
        r = self.risk_per_unit
        return (self.reward_per_unit / r) if r > 0 else 0.0


@dataclass
class Order:
    """Broker-agnostic order representation."""

    symbol: str
    side: Side
    quantity: int
    order_type: OrderType
    product: ProductType
    price: Optional[float] = None
    trigger_price: Optional[float] = None
    tag: str = ""
    order_id: Optional[str] = None
    status: OrderStatus = OrderStatus.PENDING
    filled_qty: int = 0
    average_price: float = 0.0
    status_message: str = ""


@dataclass
class Position:
    """An open (or recently closed) position with its protective levels."""

    symbol: str
    side: Side
    quantity: int
    entry_price: float
    stop_loss: float
    target: float
    strategy: str
    product: ProductType
    entry_time: datetime
    entry_order_id: Optional[str] = None
    sl_order_id: Optional[str] = None
    # Live state
    current_price: float = 0.0
    score: float = 0.0           # entry decision score, retained in the closed-trade journal
    highest_price: float = 0.0   # for trailing longs
    lowest_price: float = 1e18   # for trailing shorts
    trailing_stop: Optional[float] = None
    is_open: bool = True
    exit_price: float = 0.0
    exit_time: Optional[datetime] = None
    exit_reason: Optional[ExitReason] = None

    def unrealized_pnl(self, price: Optional[float] = None) -> float:
        px = price if price is not None else self.current_price
        return (px - self.entry_price) * self.side.sign * self.quantity

    def realized_pnl(self) -> float:
        if self.is_open:
            return 0.0
        return (self.exit_price - self.entry_price) * self.side.sign * self.quantity

    @property
    def effective_stop(self) -> float:
        """Tightest of the hard stop and the trailing stop."""
        if self.trailing_stop is None:
            return self.stop_loss
        if self.side is Side.BUY:
            return max(self.stop_loss, self.trailing_stop)
        return min(self.stop_loss, self.trailing_stop)


@dataclass
class Trade:
    """A completed round-trip, written to the journal."""

    symbol: str
    side: Side
    strategy: str
    quantity: int
    entry_price: float
    exit_price: float
    entry_time: datetime
    exit_time: datetime
    stop_loss: float
    target: float
    exit_reason: ExitReason
    score: float
    pnl: float
    charges: float = 0.0

    @property
    def net_pnl(self) -> float:
        return self.pnl - self.charges

    @property
    def return_pct(self) -> float:
        notional = self.entry_price * self.quantity
        return (self.net_pnl / notional * 100.0) if notional else 0.0


@dataclass
class SubScores:
    """The six components that feed the final decision formula (each 0..100).

    50 is neutral for the "context" scores (event/intermarket/regime/risk);
    technical and liquidity are quality scores where higher is strictly better.
    """

    technical: float = 50.0
    event: float = 50.0
    intermarket: float = 50.0
    liquidity: float = 50.0
    regime: float = 50.0
    risk: float = 50.0

    def as_dict(self) -> Dict[str, float]:
        return {
            "technical": round(self.technical, 2),
            "event": round(self.event, 2),
            "intermarket": round(self.intermarket, 2),
            "liquidity": round(self.liquidity, 2),
            "regime": round(self.regime, 2),
            "risk": round(self.risk, 2),
        }


@dataclass
class StrategyDecision:
    """The fully-explained verdict for one strategy's signal on one bar.

    This is what the requirement calls the per-strategy output object: it carries
    the base signal, every sub-score, the combined ``final_signal_score``, the
    ``trade_allowed`` boolean and the human-readable ``rejection_reasons``.
    """

    strategy_name: str
    symbol: str
    base_signal: Optional[Side]
    scores: SubScores = field(default_factory=SubScores)
    final_signal_score: float = 0.0
    trade_allowed: bool = False
    rejection_reasons: List[str] = field(default_factory=list)
    signal: Optional[Signal] = None
    notes: Dict[str, Any] = field(default_factory=dict)

    @property
    def technical_score(self) -> float:
        return self.scores.technical

    @property
    def event_score(self) -> float:
        return self.scores.event

    @property
    def intermarket_score(self) -> float:
        return self.scores.intermarket

    def to_log(self) -> Dict[str, Any]:
        return {
            "strategy": self.strategy_name,
            "symbol": self.symbol,
            "base_signal": self.base_signal.value if self.base_signal else None,
            "final_score": round(self.final_signal_score, 2),
            "trade_allowed": self.trade_allowed,
            "scores": self.scores.as_dict(),
            "rejection_reasons": self.rejection_reasons,
            **({"notes": self.notes} if self.notes else {}),
        }
