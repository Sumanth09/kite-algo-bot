"""Event scoring: turns active events into an ``event_score`` and a veto flag.

Behaviour (all configurable):
  * **Blackout veto** — no fresh, non-event-driven position within the pre/post
    window of a high-severity event (e.g. no breakout trade right before an
    earnings call). Event-driven strategies may be exempted.
  * **Alignment boost** — a confirmed positive event whose sentiment agrees with
    the trade direction raises the score (momentum continuation).
  * **Uncertainty penalty** — an imminent high-severity event with unclear
    direction lowers the score (mean-reversion during board-meeting risk, etc.).

Score is 0..100 with 50 neutral. Only *active/relevant* events move it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from intelligence.events.schema import EventPhase, EventType, MarketEvent
from utils.helpers import clamp
from utils.types import Side


@dataclass
class EventScore:
    score: float = 50.0
    blackout: bool = False           # inside a blackout window -> block new entry
    veto: bool = False               # hard block (blackout and not event-driven)
    aligned_bias: float = 0.0        # net event sentiment, side-adjusted
    reasons: List[str] = field(default_factory=list)
    events_considered: int = 0


# Default blackout windows (minutes) *before* an event, by type.
DEFAULT_PRE_BLACKOUT: Dict[str, int] = {
    EventType.EARNINGS_ANNOUNCEMENT.value: 1440,
    EventType.FINANCIAL_RESULTS.value: 1440,
    EventType.EARNINGS_CALL.value: 180,
    EventType.BOARD_MEETING.value: 360,
    EventType.MACRO_EVENT.value: 120,
    EventType.CORPORATE_ACTION.value: 120,
    "default": 45,
}
DEFAULT_POST_BLACKOUT: Dict[str, int] = {
    EventType.FINANCIAL_RESULTS.value: 60,
    EventType.EARNINGS_ANNOUNCEMENT.value: 60,
    EventType.EARNINGS_CALL.value: 45,
    "default": 20,
}


class EventScorer:
    def __init__(
        self,
        pre_blackout: Optional[Dict[str, int]] = None,
        post_blackout: Optional[Dict[str, int]] = None,
        severity_floor: float = 60.0,
        relevance_floor: float = 60.0,
        event_driven_strategies: Optional[List[str]] = None,
    ):
        self.pre_blackout = {**DEFAULT_PRE_BLACKOUT, **(pre_blackout or {})}
        self.post_blackout = {**DEFAULT_POST_BLACKOUT, **(post_blackout or {})}
        self.severity_floor = severity_floor
        self.relevance_floor = relevance_floor
        self.event_driven = set(event_driven_strategies or [])

    # ------------------------------------------------------------------
    def _pre_window(self, et: EventType) -> int:
        return self.pre_blackout.get(et.value, self.pre_blackout["default"])

    def _post_window(self, et: EventType) -> int:
        return self.post_blackout.get(et.value, self.post_blackout["default"])

    def _in_blackout(self, ev: MarketEvent, now: datetime) -> bool:
        if ev.severity_score < self.severity_floor or ev.relevance_score < self.relevance_floor:
            return False
        start = ev.event_time - timedelta(minutes=self._pre_window(ev.event_type))
        end = ev.event_time + timedelta(minutes=self._post_window(ev.event_type))
        return start <= now <= end

    # ------------------------------------------------------------------
    def score(self, side: Side, strategy: str, events: List[MarketEvent],
              now: datetime) -> EventScore:
        res = EventScore()
        if not events:
            res.reasons.append("no active events")
            return res

        is_event_driven = strategy in self.event_driven
        net_bias = 0.0
        weight_sum = 0.0
        boost = 0.0

        for ev in events:
            res.events_considered += 1
            rel = ev.relevance_score / 100.0
            sev = ev.severity_score / 100.0

            # Blackout check (safety).
            if self._in_blackout(ev, now):
                res.blackout = True
                if not is_event_driven:
                    res.veto = True
                    res.reasons.append(
                        f"blackout: {ev.event_type.value} '{ev.headline[:40]}' "
                        f"({ev.event_phase.value})"
                    )

            # Directional contribution (only meaningful with a sentiment read).
            if ev.sentiment_bias != 0.0:
                w = rel * sev * ev.confidence
                net_bias += ev.sentiment_bias * w
                weight_sum += w

            # Uncertainty penalty: imminent, high-severity, PRE, unclear direction.
            if ev.event_phase is EventPhase.PRE and sev >= 0.7 and abs(ev.sentiment_bias) < 0.2:
                boost -= 12.0 * rel

        if weight_sum > 0:
            avg_bias = net_bias / weight_sum          # -1..+1 (long-oriented)
            aligned = avg_bias if side is Side.BUY else -avg_bias
            res.aligned_bias = round(aligned, 3)
            boost += aligned * 35.0                    # up to ±35 pts

        res.score = round(clamp(50.0 + boost, 0.0, 100.0), 2)

        if res.veto:
            res.reasons.insert(0, "event blackout veto")
        elif res.aligned_bias > 0.2:
            res.reasons.append(f"events support {side.value} (bias {res.aligned_bias:+.2f})")
        elif res.aligned_bias < -0.2:
            res.reasons.append(f"events oppose {side.value} (bias {res.aligned_bias:+.2f})")
        return res
