"""Event connector interface.

A connector turns some external source (exchange disclosures, corporate filings,
earnings calendars, news feeds) into normalised ``MarketEvent`` objects. Live
HTTP connectors are best-effort: a fetch failure must never crash the trading
loop — it logs and returns whatever it has.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Optional

from intelligence.events.schema import MarketEvent


class EventConnector(ABC):
    name: str = "base"

    @abstractmethod
    def fetch(self, symbols: Optional[List[str]] = None) -> List[MarketEvent]:
        """Return current events (optionally filtered to ``symbols``)."""

    def healthy(self) -> bool:
        return True
