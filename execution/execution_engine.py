"""Execution engine: turns an approved signal into live orders, safely.

Entry uses a marketable LIMIT (price + small offset) instead of a naked MARKET
order to bound slippage. Immediately after a confirmed entry fill, a protective
SL-M stop is placed so the position is never left unprotected. Exits cancel the
resting stop first, then flatten.

Everything routes through ``BrokerBase`` so paper and live share this code path.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from broker.base import BrokerBase
from config.settings import ExecutionConfig
from data.instruments import InstrumentMaster
from utils.helpers import round_to_tick
from utils.logger import get_logger
from utils.types import (ExitReason, Order, OrderStatus, OrderType, Position,
                         ProductType, Side, Signal)

logger = get_logger("execution")


class ExecutionEngine:
    def __init__(self, broker: BrokerBase, cfg: ExecutionConfig,
                 instruments: InstrumentMaster):
        self.broker = broker
        self.cfg = cfg
        self.instruments = instruments

    # ------------------------------------------------------------------
    def _entry_price(self, signal: Signal) -> float:
        """Marketable-limit price: cross the spread by a small offset."""
        offset = signal.entry_price * self.cfg.limit_offset_pct / 100.0
        px = signal.entry_price + signal.side.sign * offset
        return round_to_tick(px, self.instruments.tick_size(signal.symbol))

    def open_position(self, signal: Signal, quantity: int) -> Optional[Position]:
        """Place entry + protective stop. Returns Position on confirmed fill."""
        # Final fail-closed guard, even if RiskManager was bypassed.
        if signal.side is Side.BUY and not (signal.stop_loss < signal.entry_price < signal.target):
            logger.error("Refusing BUY %s with invalid stop/entry/target geometry", signal.symbol)
            return None
        if signal.side is Side.SELL and not (signal.target < signal.entry_price < signal.stop_loss):
            logger.error("Refusing SELL %s with invalid target/entry/stop geometry", signal.symbol)
            return None
        tick = self.instruments.tick_size(signal.symbol)
        entry_type = (
            OrderType.LIMIT if self.cfg.entry_order_type.upper() == "LIMIT"
            else OrderType.MARKET
        )
        entry = Order(
            symbol=signal.symbol,
            side=signal.side,
            quantity=quantity,
            order_type=entry_type,
            product=self.cfg.product,
            price=self._entry_price(signal) if entry_type is OrderType.LIMIT else None,
            tag=signal.strategy[:12],
        )
        placed = self.broker.place_order(entry)
        if placed.status is OrderStatus.REJECTED:
            logger.error("Entry rejected for %s: %s", signal.symbol, placed.status_message)
            return None

        filled = self._await_fill(placed)
        if filled is None or filled.filled_qty <= 0:
            logger.warning("Entry not filled for %s; cancelling.", signal.symbol)
            self._safe_cancel(placed.order_id)
            return None

        fill_price = filled.average_price or signal.entry_price
        pos = Position(
            symbol=signal.symbol,
            side=signal.side,
            quantity=filled.filled_qty,
            entry_price=fill_price,
            stop_loss=round_to_tick(signal.stop_loss, tick),
            target=round_to_tick(signal.target, tick),
            strategy=signal.strategy,
            product=self.cfg.product,
            entry_time=signal.timestamp,
            entry_order_id=filled.order_id,
            current_price=fill_price,
            score=float(signal.score),
        )
        self._place_protective_stop(pos)
        logger.info(
            "OPEN %s %s x%d @ %.2f | SL=%.2f TGT=%.2f (%s, score=%.1f)",
            pos.side.value, pos.symbol, pos.quantity, pos.entry_price,
            pos.stop_loss, pos.target, pos.strategy, signal.score,
        )
        return pos

    def _place_protective_stop(self, pos: Position) -> None:
        stop_side = pos.side.opposite
        order_type = OrderType.SLM if self.cfg.use_slm_for_stops else OrderType.SL
        stop = Order(
            symbol=pos.symbol,
            side=stop_side,
            quantity=pos.quantity,
            order_type=order_type,
            product=pos.product,
            trigger_price=pos.stop_loss,
            price=None if order_type is OrderType.SLM else pos.stop_loss,
            tag=f"SL:{pos.strategy}"[:12],
        )
        placed = self.broker.place_order(stop)
        if placed.status is OrderStatus.REJECTED:
            logger.error(
                "Protective stop REJECTED for %s — flattening for safety.", pos.symbol
            )
            self.flatten(pos, ExitReason.STOP_LOSS)
            return
        pos.sl_order_id = placed.order_id

    def update_stop(self, pos: Position, new_stop: float) -> None:
        """Modify the resting protective stop (used for trailing)."""
        if pos.sl_order_id is None:
            return
        try:
            self.broker.modify_order(pos.sl_order_id, trigger_price=new_stop, **({} if self.cfg.use_slm_for_stops else {"price": new_stop}))
            pos.stop_loss = new_stop
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to modify stop for %s: %s", pos.symbol, exc)

    def flatten(self, pos: Position, reason: ExitReason,
                price: Optional[float] = None, now: Optional[datetime] = None) -> Position:
        """Cancel the resting stop and exit at market (protective)."""
        self._safe_cancel(pos.sl_order_id)
        exit_order = Order(
            symbol=pos.symbol,
            side=pos.side.opposite,
            quantity=pos.quantity,
            order_type=OrderType.MARKET,  # exits prioritise certainty of fill
            product=pos.product,
            tag=f"X:{reason.value}"[:12],
        )
        placed = self.broker.place_order(exit_order)
        filled = self._await_fill(placed)
        exit_price = (filled.average_price if filled else None) or price or pos.current_price
        pos.is_open = False
        pos.exit_price = exit_price
        pos.exit_reason = reason
        pos.exit_time = now or datetime.now()
        logger.info(
            "CLOSE %s %s x%d @ %.2f (%s) pnl=%.2f",
            pos.side.value, pos.symbol, pos.quantity, exit_price,
            reason.value, pos.realized_pnl(),
        )
        return pos

    # ------------------------------------------------------------------
    def _await_fill(self, order: Order, polls: int = 5) -> Optional[Order]:
        """Poll for a terminal state. Paper broker fills synchronously."""
        if order.status is OrderStatus.COMPLETE:
            return order
        if order.order_id is None:
            return None
        for _ in range(polls):
            try:
                latest = self.broker.order_status(order.order_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("order_status failed: %s", exc)
                return order if order.filled_qty > 0 else None
            if latest.status in (OrderStatus.COMPLETE, OrderStatus.REJECTED, OrderStatus.CANCELLED):
                return latest
        return None

    def _safe_cancel(self, order_id: Optional[str]) -> None:
        if not order_id:
            return
        try:
            self.broker.cancel_order(order_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Cancel no-op for %s: %s", order_id, exc)
