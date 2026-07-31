"""Event intelligence engine.

Orchestrates connectors -> enrich/classify -> store, and exposes the query API
the trading pipeline uses:

    get_active_events(symbol, now)  -> events whose window overlaps ``now``
    upcoming(symbol, now, horizon)  -> scheduled events within a look-ahead
    event_risk(symbol, now)         -> 0..100 aggregate near-term event risk

Designed to run in backtest (CSV / preloaded store) and live (periodic connector
refresh) with the same query surface.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, List, Optional

from intelligence.events.classifier import classify_phase, enrich
from intelligence.events.connectors.base import EventConnector
from intelligence.events.schema import EventPhase, MarketEvent
from intelligence.events.store import EventStore
from utils.logger import get_logger

logger = get_logger("event_engine")


class EventIntelligence:
    def __init__(
        self,
        store: Optional[EventStore] = None,
        connectors: Optional[List[EventConnector]] = None,
        universe: Optional[List[str]] = None,
        default_horizon_minutes: int = 1440,
    ):
        self.store = store or EventStore()
        self.connectors = connectors or []
        self.universe = universe or []
        self.horizon = timedelta(minutes=default_horizon_minutes)

    # ------------------------------------------------------------------
    def refresh(self, symbols: Optional[List[str]] = None) -> int:
        """Pull from all connectors, enrich, and store. Returns new-event count."""
        symbols = symbols or self.universe
        added = 0
        for conn in self.connectors:
            try:
                events = conn.fetch(symbols)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Connector %s failed: %s", conn.name, exc)
                continue
            for ev in events:
                enrich(ev, self.universe)
                if self.store.add(ev):
                    added += 1
        if added:
            logger.info("Event refresh added %d new events.", added)
        return added

    # ------------------------------------------------------------------
    def get_active_events(self, symbol: str, now: datetime,
                          horizon: Optional[timedelta] = None) -> List[MarketEvent]:
        """Events relevant *right now*: currently LIVE, or PRE within horizon,
        or recently POST (within the horizon behind ``now``)."""
        horizon = horizon or self.horizon
        start = now - horizon
        end = now + horizon
        active: List[MarketEvent] = []
        for ev in self.store.window(symbol, start, end):
            ev.event_phase = classify_phase(ev, now)
            active.append(ev)
        return active

    def upcoming(self, symbol: str, now: datetime,
                 horizon: Optional[timedelta] = None) -> List[MarketEvent]:
        horizon = horizon or self.horizon
        return [e for e in self.store.window(symbol, now, now + horizon)
                if e.event_time >= now]

    def event_risk(self, symbol: str, now: datetime,
                   horizon: Optional[timedelta] = None) -> float:
        """Aggregate near-term event risk (0..100) for a symbol.

        Weighted by severity, relevance and proximity — an imminent high-severity
        earnings result scores near 100; a distant minor disclosure scores low.
        """
        events = self.get_active_events(symbol, now, horizon)
        if not events:
            return 0.0
        horizon = horizon or self.horizon
        peak = 0.0
        for ev in events:
            proximity = self._proximity(ev, now, horizon)
            weight = (ev.severity_score / 100.0) * (ev.relevance_score / 100.0)
            phase_mult = 1.0 if ev.event_phase is EventPhase.LIVE else 0.85
            peak = max(peak, weight * proximity * phase_mult * 100.0)
        return round(min(100.0, peak), 2)

    @staticmethod
    def _proximity(ev: MarketEvent, now: datetime, horizon: timedelta) -> float:
        """1.0 at/around the event, decaying to ~0 at the horizon edges."""
        delta = abs((ev.event_time - now).total_seconds())
        span = max(1.0, horizon.total_seconds())
        return max(0.0, 1.0 - delta / span)

    # ------------------------------------------------------------------
    def market_event_risk(self, now: datetime,
                          symbols: Optional[List[str]] = None) -> float:
        """Universe-wide near-term event risk (feeds the market context)."""
        symbols = symbols or self.universe
        if not symbols:
            return 0.0
        risks = [self.event_risk(s, now) for s in symbols]
        return round(max(risks) if risks else 0.0, 2)
