"""Normalised event schema.

Every connector (exchange disclosures, corporate filings, earnings calendars,
news) maps its raw payload into a single ``MarketEvent`` so the rest of the
system reasons about events uniformly. Framework-agnostic (no pandas / no HTTP).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, Optional


class EventType(str, Enum):
    """Company / market event taxonomy the bot watches."""

    PRODUCT_LAUNCH = "product_launch"
    EARNINGS_ANNOUNCEMENT = "earnings_announcement"
    EARNINGS_CALL = "earnings_call"
    ANNUAL_REPORT = "annual_report"
    AGM = "agm"
    INVESTOR_PRESENTATION = "investor_presentation"
    ANALYST_MEET = "analyst_meet"
    CONFERENCE = "conference"
    MANAGEMENT_COMMENTARY = "management_commentary"
    EXCHANGE_DISCLOSURE = "exchange_disclosure"
    CORPORATE_ACTION = "corporate_action"
    BOARD_MEETING = "board_meeting"
    FINANCIAL_RESULTS = "financial_results"
    MACRO_EVENT = "macro_event"
    OTHER = "other"


class EventPhase(str, Enum):
    """Where ``now`` sits relative to the event."""

    PRE = "pre-event"
    LIVE = "live-event"
    POST = "post-event"


# Default per-type severity (0..100) — how much the event can move price.
DEFAULT_SEVERITY: Dict[EventType, float] = {
    EventType.EARNINGS_ANNOUNCEMENT: 85,
    EventType.FINANCIAL_RESULTS: 85,
    EventType.MACRO_EVENT: 80,
    EventType.EARNINGS_CALL: 70,
    EventType.BOARD_MEETING: 65,
    EventType.CORPORATE_ACTION: 60,
    EventType.PRODUCT_LAUNCH: 55,
    EventType.ANNUAL_REPORT: 50,
    EventType.ANALYST_MEET: 45,
    EventType.AGM: 45,
    EventType.EXCHANGE_DISCLOSURE: 45,
    EventType.CONFERENCE: 40,
    EventType.INVESTOR_PRESENTATION: 40,
    EventType.MANAGEMENT_COMMENTARY: 40,
    EventType.OTHER: 30,
}


@dataclass
class MarketEvent:
    """A single normalised event record (also the backtest/audit row)."""

    event_id: str
    source: str
    company_name: str
    symbol: str
    sector: str
    event_type: EventType
    headline: str
    event_time: datetime
    effective_date: Optional[date] = None
    event_phase: EventPhase = EventPhase.PRE
    severity_score: float = 50.0        # 0..100 potential impact
    relevance_score: float = 50.0       # 0..100 relevance to our universe
    sentiment_bias: float = 0.0         # -1 (bearish) .. +1 (bullish), 0 neutral
    confidence: float = 0.5             # 0..1 confidence if inferred
    raw_payload: Dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> Dict[str, Any]:
        """Flat dict for CSV/JSONL persistence."""
        return {
            "event_id": self.event_id,
            "source": self.source,
            "company_name": self.company_name,
            "symbol": self.symbol,
            "sector": self.sector,
            "event_type": self.event_type.value,
            "headline": self.headline,
            "event_time": self.event_time.isoformat(),
            "effective_date": self.effective_date.isoformat() if self.effective_date else "",
            "event_phase": self.event_phase.value,
            "severity_score": round(self.severity_score, 2),
            "relevance_score": round(self.relevance_score, 2),
            "sentiment_bias": round(self.sentiment_bias, 3),
            "confidence": round(self.confidence, 3),
        }

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "MarketEvent":
        eff = row.get("effective_date") or ""
        return cls(
            event_id=str(row.get("event_id", "")),
            source=str(row.get("source", "csv")),
            company_name=str(row.get("company_name", "")),
            symbol=str(row.get("symbol", "")).upper(),
            sector=str(row.get("sector", "other")),
            event_type=_coerce_type(row.get("event_type", "other")),
            headline=str(row.get("headline", "")),
            event_time=_parse_dt(row.get("event_time")),
            effective_date=date.fromisoformat(eff) if eff else None,
            event_phase=EventPhase(row.get("event_phase", "pre-event"))
            if row.get("event_phase") else EventPhase.PRE,
            severity_score=float(row.get("severity_score", 50) or 50),
            relevance_score=float(row.get("relevance_score", 50) or 50),
            sentiment_bias=float(row.get("sentiment_bias", 0) or 0),
            confidence=float(row.get("confidence", 0.5) or 0.5),
            raw_payload=dict(row.get("raw_payload", {})),
        )


def _coerce_type(value: Any) -> EventType:
    try:
        return EventType(str(value).lower())
    except ValueError:
        return EventType.OTHER


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return datetime.now()
