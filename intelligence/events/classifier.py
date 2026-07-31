"""Event classification helpers: phase, severity, relevance, sentiment.

Connectors provide raw fields; the classifier fills in / normalises the derived
scores and computes the phase relative to a reference time. All heuristics are
transparent and rule-based (no ML black box) so decisions stay explainable.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable

from intelligence.events.schema import (DEFAULT_SEVERITY, EventPhase, EventType,
                                        MarketEvent)

# Simple polarity lexicons for headline sentiment when a source gives none.
_POSITIVE = {
    "beats", "beat", "record", "surge", "growth", "profit", "wins", "win",
    "launch", "expansion", "upgrade", "strong", "rise", "jumps", "approval",
    "order", "contract", "dividend", "bonus", "acquire", "partnership",
}
_NEGATIVE = {
    "miss", "misses", "loss", "fraud", "probe", "downgrade", "weak", "fall",
    "falls", "cuts", "cut", "resign", "resigns", "delay", "recall", "penalty",
    "default", "lawsuit", "warning", "slump", "decline", "ban",
}

# How long an event stays "LIVE" after event_time (minutes) by type.
_LIVE_WINDOW = {
    EventType.EARNINGS_CALL: 120,
    EventType.ANALYST_MEET: 120,
    EventType.CONFERENCE: 240,
    EventType.AGM: 180,
    EventType.BOARD_MEETING: 120,
    EventType.PRODUCT_LAUNCH: 90,
}
_DEFAULT_LIVE_WINDOW = 60


def infer_sentiment(headline: str) -> float:
    """Return a -1..+1 polarity from a headline using a small lexicon."""
    if not headline:
        return 0.0
    words = {w.strip(".,!?:;()").lower() for w in headline.split()}
    pos = len(words & _POSITIVE)
    neg = len(words & _NEGATIVE)
    if pos == neg:
        return 0.0
    return max(-1.0, min(1.0, (pos - neg) / max(1, pos + neg)))


def default_severity(event_type: EventType) -> float:
    return DEFAULT_SEVERITY.get(event_type, 40.0)


def classify_phase(event: MarketEvent, now: datetime) -> EventPhase:
    """Compute pre/live/post relative to ``now``."""
    live_minutes = _LIVE_WINDOW.get(event.event_type, _DEFAULT_LIVE_WINDOW)
    live_end = event.event_time + timedelta(minutes=live_minutes)
    if now < event.event_time:
        return EventPhase.PRE
    if now <= live_end:
        return EventPhase.LIVE
    return EventPhase.POST


def enrich(event: MarketEvent, universe: Iterable[str] | None = None) -> MarketEvent:
    """Fill in missing derived scores in place and return the event."""
    if not event.severity_score or event.severity_score == 50.0:
        event.severity_score = default_severity(event.event_type)
    if event.sentiment_bias == 0.0:
        event.sentiment_bias = infer_sentiment(event.headline)
    if universe is not None:
        watched = {s.upper() for s in universe}
        event.relevance_score = 85.0 if event.symbol.upper() in watched else 40.0
    return event
