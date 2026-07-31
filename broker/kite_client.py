"""Zerodha Kite Connect broker adapter.

Wraps ``kiteconnect.KiteConnect`` behind ``BrokerBase`` and adds the safeguards
the spec requires:
  * order-rate throttling (per-second + per-day caps)
  * retry-with-backoff on transient network errors
  * pre-trade field validation
  * safe handling / surfacing of rejections

The SDK is imported lazily so the rest of the project (paper/backtest) runs
without ``kiteconnect`` installed.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional

from broker.base import BrokerBase, BrokerError
from utils.helpers import retry_with_backoff, round_to_tick
from utils.logger import get_logger
from utils.types import Order, OrderStatus, OrderType, ProductType, Side

logger = get_logger("kite_client")

_STATUS_MAP = {
    "COMPLETE": OrderStatus.COMPLETE,
    "REJECTED": OrderStatus.REJECTED,
    "CANCELLED": OrderStatus.CANCELLED,
    "OPEN": OrderStatus.OPEN,
    "TRIGGER PENDING": OrderStatus.OPEN,
    "PUT ORDER REQ RECEIVED": OrderStatus.PENDING,
    "VALIDATION PENDING": OrderStatus.PENDING,
}


class _RateLimiter:
    """Token-bucket-ish limiter: N orders/sec and a hard daily ceiling."""

    def __init__(self, per_second: float, per_day: int):
        self._min_interval = 1.0 / per_second if per_second > 0 else 0.0
        self._per_day = per_day
        self._recent: Deque[float] = deque()
        self._day_count = 0
        self._lock = threading.Lock()

    def acquire(self) -> None:
        with self._lock:
            if self._day_count >= self._per_day:
                raise BrokerError(f"Daily order cap ({self._per_day}) reached.")
            now = time.monotonic()
            if self._recent:
                wait = self._min_interval - (now - self._recent[-1])
                if wait > 0:
                    time.sleep(wait)
            self._recent.append(time.monotonic())
            self._day_count += 1


class KiteBroker(BrokerBase):
    name = "kite"

    def __init__(
        self,
        api_key: str,
        access_token: str,
        per_second: float = 3.0,
        per_day: int = 200,
        retries: int = 3,
    ):
        try:
            from kiteconnect import KiteConnect  # noqa: WPS433 lazy import
        except ImportError as exc:  # pragma: no cover
            raise BrokerError(
                "kiteconnect not installed. `pip install kiteconnect` for live mode."
            ) from exc

        if not api_key or not access_token:
            raise BrokerError("KiteBroker requires api_key and access_token.")

        self._kite = KiteConnect(api_key=api_key)
        self._kite.set_access_token(access_token)
        self._limiter = _RateLimiter(per_second, per_day)
        self._retries = retries
        self._ltp_cache: Dict[str, float] = {}

    # ---------- helpers ----------
    def _call(self, fn, *args, **kwargs):
        return retry_with_backoff(
            lambda: fn(*args, **kwargs),
            retries=self._retries,
            exceptions=(Exception,),
            on_error=lambda n, e: logger.warning("Kite API retry %d: %s", n, e),
        )

    @staticmethod
    def _kite_order_type(ot: OrderType):
        return {
            OrderType.MARKET: "MARKET",
            OrderType.LIMIT: "LIMIT",
            OrderType.SL: "SL",
            OrderType.SLM: "SL-M",
        }[ot]

    def _validate(self, order: Order) -> None:
        if order.quantity <= 0:
            raise BrokerError(f"Rejecting non-positive qty for {order.symbol}.")
        if order.order_type is OrderType.LIMIT and not order.price:
            raise BrokerError("LIMIT order missing price.")
        if order.order_type in (OrderType.SL, OrderType.SLM) and not order.trigger_price:
            raise BrokerError("Stop order missing trigger_price.")

    # ---------- BrokerBase ----------
    def place_order(self, order: Order) -> Order:
        self._validate(order)
        self._limiter.acquire()
        params = dict(
            variety=self._kite.VARIETY_REGULAR,
            exchange=self._kite.EXCHANGE_NSE,
            tradingsymbol=order.symbol,
            transaction_type=(
                self._kite.TRANSACTION_TYPE_BUY
                if order.side is Side.BUY
                else self._kite.TRANSACTION_TYPE_SELL
            ),
            quantity=order.quantity,
            product=order.product.value,
            order_type=self._kite_order_type(order.order_type),
            validity=self._kite.VALIDITY_DAY,
            tag=order.tag[:20] if order.tag else None,
        )
        if order.price is not None:
            params["price"] = round_to_tick(order.price)
        if order.trigger_price is not None:
            params["trigger_price"] = round_to_tick(order.trigger_price)

        try:
            order_id = self._call(self._kite.place_order, **params)
            order.order_id = str(order_id)
            order.status = OrderStatus.PENDING
            logger.info("Placed Kite order %s: %s %s x%d",
                        order.order_id, order.side.value, order.symbol, order.quantity)
        except Exception as exc:  # noqa: BLE001
            order.status = OrderStatus.REJECTED
            order.status_message = str(exc)
            logger.error("Kite order REJECTED for %s: %s", order.symbol, exc)
        return order

    def modify_order(self, order_id: str, **changes) -> Order:
        self._limiter.acquire()
        kite_params = {}
        if "price" in changes and changes["price"] is not None:
            kite_params["price"] = round_to_tick(changes["price"])
        if "trigger_price" in changes and changes["trigger_price"] is not None:
            kite_params["trigger_price"] = round_to_tick(changes["trigger_price"])
        if "quantity" in changes:
            kite_params["quantity"] = changes["quantity"]
        self._call(
            self._kite.modify_order,
            variety=self._kite.VARIETY_REGULAR,
            order_id=order_id,
            **kite_params,
        )
        return self.order_status(order_id)

    def cancel_order(self, order_id: str) -> None:
        self._limiter.acquire()
        self._call(
            self._kite.cancel_order,
            variety=self._kite.VARIETY_REGULAR,
            order_id=order_id,
        )

    def order_status(self, order_id: str) -> Order:
        history = self._call(self._kite.order_history, order_id=order_id)
        last = history[-1] if history else {}
        order = Order(
            symbol=last.get("tradingsymbol", ""),
            side=Side.BUY if last.get("transaction_type") == "BUY" else Side.SELL,
            quantity=int(last.get("quantity", 0)),
            order_type=OrderType.MARKET,
            product=ProductType(last.get("product", "MIS")),
            order_id=order_id,
        )
        order.status = _STATUS_MAP.get(last.get("status", ""), OrderStatus.PENDING)
        order.filled_qty = int(last.get("filled_quantity", 0))
        order.average_price = float(last.get("average_price", 0.0) or 0.0)
        order.status_message = last.get("status_message", "") or ""
        return order

    def get_positions(self) -> List[Dict]:
        data = self._call(self._kite.positions)
        return data.get("net", [])

    def available_margin(self) -> float:
        data = self._call(self._kite.margins, segment="equity")
        return float(data.get("available", {}).get("live_balance", 0.0))

    def ltp(self, symbol: str) -> Optional[float]:
        key = f"NSE:{symbol}"
        try:
            data = self._call(self._kite.ltp, [key])
            price = float(data[key]["last_price"])
            self._ltp_cache[symbol] = price
            return price
        except Exception as exc:  # noqa: BLE001
            logger.warning("LTP fetch failed for %s: %s", symbol, exc)
            return self._ltp_cache.get(symbol)

    def healthy(self) -> bool:
        try:
            self._call(self._kite.margins, segment="equity")
            return True
        except Exception:  # noqa: BLE001
            return False
