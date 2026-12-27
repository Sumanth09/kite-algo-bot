"""Position manager: tracks open positions and decides exits every bar/tick.

Exit precedence (first match wins):
  1. hard stop-loss / trailing stop breach
  2. target reached
  3. time stop (max holding bars) or session square-off
  4. strategy invalidation (optional callback)

Trailing logic: once price moves in favour by ``trail_trigger_r`` multiples of
initial risk, a stop is trailed at ``trail_atr_mult`` * ATR (or a fixed R
give-back) behind the extreme, never loosening.
"""
from __future__ import annotations

from datetime import datetime, time
from typing import Dict, List, Optional

from utils.helpers import round_to_tick
from utils.logger import get_logger
from utils.market_calendar import is_square_off_time
from utils.types import ExitReason, Position, Side

logger = get_logger("positions")


def build_position_manager(cfg) -> "PositionManager":
    """Construct a PositionManager from AppConfig, respecting the trading style.

    Swing uses daily bars, so ``max_holding_bars`` becomes ``max_hold_days`` and
    session square-off is disabled (positions carry overnight).
    """
    if cfg.intraday:
        return PositionManager(
            max_holding_bars=60, trail_trigger_r=1.0, trail_give_back_r=0.7,
            product=cfg.execution.product.value, intraday=True,
            paper_mode=getattr(cfg.mode, "value", cfg.mode) == "paper",
            square_off_time=cfg.session.square_off_time,
        )
    return PositionManager(
        max_holding_bars=cfg.swing.max_hold_days,
        trail_trigger_r=cfg.swing.trail_trigger_r,
        trail_give_back_r=cfg.swing.trail_give_back_r,
        product=cfg.execution.product.value, intraday=False,
    )


class PositionManager:
    def __init__(
        self,
        max_holding_bars: int = 60,
        trail_trigger_r: float = 1.0,
        trail_give_back_r: float = 0.7,
        product: str = "MIS",
        intraday: bool = True,
        paper_mode: bool = False,
        square_off_time: str = "15:10",
    ):
        self.max_holding_bars = max_holding_bars
        self.trail_trigger_r = trail_trigger_r
        self.trail_give_back_r = trail_give_back_r
        self.product = product
        # Swing (intraday=False) positions carry overnight — no session square-off.
        self.intraday = intraday
        self.paper_mode = paper_mode
        self.square_off_time = time.fromisoformat(square_off_time)
        self._positions: Dict[str, Position] = {}
        self._bars_held: Dict[str, int] = {}

    # ------------------------------------------------------------------
    def add(self, pos: Position) -> None:
        self._positions[pos.symbol] = pos
        self._bars_held[pos.symbol] = 0
        pos.highest_price = pos.entry_price
        pos.lowest_price = pos.entry_price

    def remove(self, symbol: str) -> None:
        self._positions.pop(symbol, None)
        self._bars_held.pop(symbol, None)

    def open_positions(self) -> List[Position]:
        return [p for p in self._positions.values() if p.is_open]

    def get(self, symbol: str) -> Optional[Position]:
        return self._positions.get(symbol)

    def has(self, symbol: str) -> bool:
        return symbol in self._positions

    def total_unrealized(self, prices: Dict[str, float]) -> float:
        return sum(
            p.unrealized_pnl(prices.get(p.symbol, p.current_price))
            for p in self.open_positions()
        )

    # ------------------------------------------------------------------
    def on_bar_close(self, symbol: str) -> None:
        if symbol in self._bars_held:
            self._bars_held[symbol] += 1

    def update_trailing(self, pos: Position, price: float, atr: Optional[float] = None) -> None:
        """Ratchet the trailing stop in the trade's favour only."""
        initial_risk = abs(pos.entry_price - pos.stop_loss)
        if initial_risk <= 0:
            return
        pos.highest_price = max(pos.highest_price, price)
        pos.lowest_price = min(pos.lowest_price, price)

        if pos.side is Side.BUY:
            move = (pos.highest_price - pos.entry_price) / initial_risk
            if move >= self.trail_trigger_r:
                give_back = self.trail_give_back_r * initial_risk
                new_stop = round_to_tick(pos.highest_price - give_back)
                pos.trailing_stop = new_stop if pos.trailing_stop is None else max(pos.trailing_stop, new_stop)
        else:
            move = (pos.entry_price - pos.lowest_price) / initial_risk
            if move >= self.trail_trigger_r:
                give_back = self.trail_give_back_r * initial_risk
                new_stop = round_to_tick(pos.lowest_price + give_back)
                pos.trailing_stop = new_stop if pos.trailing_stop is None else min(pos.trailing_stop, new_stop)

    # ------------------------------------------------------------------
    def evaluate_exit(
        self,
        pos: Position,
        price: float,
        now: datetime,
        atr: Optional[float] = None,
        invalidated: bool = False,
    ) -> Optional[ExitReason]:
        """Return an ExitReason if the position should be closed now."""
        pos.current_price = price
        self.update_trailing(pos, price, atr)

        stop = pos.effective_stop
        if pos.side is Side.BUY:
            if price <= stop:
                return ExitReason.TRAILING_STOP if pos.trailing_stop and stop == pos.trailing_stop else ExitReason.STOP_LOSS
            if price >= pos.target:
                return ExitReason.TARGET
        else:
            if price >= stop:
                return ExitReason.TRAILING_STOP if pos.trailing_stop and stop == pos.trailing_stop else ExitReason.STOP_LOSS
            if price <= pos.target:
                return ExitReason.TARGET

        if self.intraday and self.paper_mode:
            try:
                held_minutes = (now - pos.entry_time).total_seconds() / 60.0
                initial_risk = abs(pos.entry_price - pos.stop_loss)
                unrealized_r = ((price - pos.entry_price) / initial_risk
                                if pos.side is Side.BUY and initial_risk > 0 else 0.0)
                if held_minutes >= 45.0 and unrealized_r < 0.5:
                    return ExitReason.TIME_STOP
            except (TypeError, ValueError):
                pass
        if self.intraday and (
            (self.paper_mode and now.time() >= self.square_off_time)
            or (not self.paper_mode and is_square_off_time(now, self.product))
        ):
            return ExitReason.SQUARE_OFF
        if self._bars_held.get(pos.symbol, 0) >= self.max_holding_bars:
            return ExitReason.TIME_STOP
        if invalidated:
            return ExitReason.INVALIDATION
        return None
