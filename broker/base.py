"""Broker abstraction.

Every execution path (live Upstox, paper, backtest) implements ``BrokerBase`` so
the rest of the system never imports a broker SDK directly. This is what makes
paper/live swap-in safe.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, List, Optional

from utils.types import Order


class BrokerError(Exception):
    """Raised for recoverable broker/API failures."""


class BrokerBase(ABC):
    """Minimal order + account surface the engine depends on."""

    name: str = "base"

    @abstractmethod
    def place_order(self, order: Order) -> Order:
        """Submit an order; returns the order with ``order_id``/status populated."""

    @abstractmethod
    def modify_order(self, order_id: str, **changes) -> Order:
        ...

    @abstractmethod
    def cancel_order(self, order_id: str) -> None:
        ...

    @abstractmethod
    def order_status(self, order_id: str) -> Order:
        ...

    @abstractmethod
    def get_positions(self) -> List[Dict]:
        ...

    @abstractmethod
    def available_margin(self) -> float:
        ...

    @abstractmethod
    def ltp(self, symbol: str) -> Optional[float]:
        """Last traded price, or None if unavailable."""

    def healthy(self) -> bool:
        """Lightweight connectivity probe used by the API kill switch."""
        return True
