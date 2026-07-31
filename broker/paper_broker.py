"""In-memory simulated broker for paper trading and backtesting.

Fills are modelled realistically enough to be honest without pretending to be a
matching engine:
  * MARKET / marketable LIMIT fill at the current price plus a slippage haircut.
  * SL / SL-M fill when the feed's price crosses the trigger.
The engine feeds prices in via ``on_price`` each bar/tick.
"""
from __future__ import annotations

import itertools
from typing import Dict, List, Optional

from broker.base import BrokerBase
from utils.helpers import round_to_tick
from utils.logger import get_logger
from utils.types import Order, OrderStatus, OrderType, Side

logger = get_logger("paper_broker")


class PaperBroker(BrokerBase):
    name = "paper"

    def __init__(self, starting_margin: float, slippage_pct: float = 0.03):
        self._margin = starting_margin
        self._slippage_pct = slippage_pct / 100.0
        self._orders: Dict[str, Order] = {}
        self._prices: Dict[str, float] = {}
        self._positions: Dict[str, Dict] = {}
        self._counter = itertools.count(1)

    # ----- price feed injected by the engine -----
    def on_price(self, symbol: str, price: float) -> None:
        self._prices[symbol] = price
        self._try_fill_pending(symbol, price)

    def ltp(self, symbol: str) -> Optional[float]:
        return self._prices.get(symbol)

    # ----- BrokerBase -----
    def place_order(self, order: Order) -> Order:
        order.order_id = f"PAPER-{next(self._counter)}"
        self._orders[order.order_id] = order
        price = self._prices.get(order.symbol)

        if order.order_type in (OrderType.MARKET, OrderType.LIMIT) and price is not None:
            if self._is_marketable(order, price):
                self._fill(order, price)
            else:
                order.status = OrderStatus.OPEN
        else:
            order.status = OrderStatus.OPEN  # SL/SL-M wait for trigger
        logger.info(
            "PAPER order %s %s %s x%d -> %s",
            order.order_id, order.side.value, order.symbol,
            order.quantity, order.status.value,
        )
        return order

    def modify_order(self, order_id: str, **changes) -> Order:
        order = self._orders[order_id]
        for key, val in changes.items():
            setattr(order, key, val)
        return order

    def cancel_order(self, order_id: str) -> None:
        order = self._orders.get(order_id)
        if order and order.status in (OrderStatus.OPEN, OrderStatus.PENDING):
            order.status = OrderStatus.CANCELLED

    def order_status(self, order_id: str) -> Order:
        return self._orders[order_id]

    def get_positions(self) -> List[Dict]:
        return list(self._positions.values())

    def available_margin(self) -> float:
        return self._margin

    # ----- internals -----
    def _is_marketable(self, order: Order, price: float) -> bool:
        if order.order_type is OrderType.MARKET or order.price is None:
            return True
        if order.side is Side.BUY:
            return price <= order.price
        return price >= order.price

    def _slip(self, side: Side, price: float) -> float:
        # Buyers pay up, sellers receive less.
        adj = price * self._slippage_pct
        return round_to_tick(price + adj if side is Side.BUY else price - adj)

    def _fill(self, order: Order, price: float) -> None:
        fill_price = self._slip(order.side, price)
        order.average_price = fill_price
        order.filled_qty = order.quantity
        order.status = OrderStatus.COMPLETE
        self._apply_to_position(order, fill_price)

    def _try_fill_pending(self, symbol: str, price: float) -> None:
        for order in list(self._orders.values()):
            if order.symbol != symbol or order.status is not OrderStatus.OPEN:
                continue
            if order.order_type in (OrderType.SL, OrderType.SLM):
                trig = order.trigger_price or 0.0
                # SELL stop (protect long) triggers when price falls to/below.
                # BUY stop (protect short) triggers when price rises to/above.
                hit = price <= trig if order.side is Side.SELL else price >= trig
                if hit:
                    self._fill(order, price)
            elif order.order_type is OrderType.LIMIT and self._is_marketable(order, price):
                self._fill(order, price)

    def _apply_to_position(self, order: Order, price: float) -> None:
        pos = self._positions.get(order.symbol, {"symbol": order.symbol, "quantity": 0, "average_price": 0.0})
        signed = order.filled_qty * order.side.sign
        new_qty = pos["quantity"] + signed
        notional = price * order.filled_qty
        # Margin bookkeeping (simplified — no leverage modelling).
        self._margin -= notional * order.side.sign * 0  # placeholder, tracked by portfolio
        pos["quantity"] = new_qty
        pos["average_price"] = price if pos["quantity"] != 0 else 0.0
        self._positions[order.symbol] = pos
