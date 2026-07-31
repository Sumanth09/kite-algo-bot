"""Synthetic event generator for demos / tests / offline backtests.

Produces a plausible calendar (results, board meetings, product launches, etc.)
across the universe so the event pipeline can be exercised end-to-end without a
live feed. NOT a substitute for a real event source in deployment.
"""
from __future__ import annotations

import random
from datetime import datetime, time, timedelta
from typing import List

from intelligence.events.schema import EventType, MarketEvent
from intelligence.intermarket.assets import sector_of

_HEADLINES = {
    EventType.FINANCIAL_RESULTS: ["Q results: PAT beats estimates", "Quarterly results in line"],
    EventType.EARNINGS_CALL: ["Management earnings call scheduled", "Post-results analyst call"],
    EventType.BOARD_MEETING: ["Board meeting to consider results", "Board meet for fund raise"],
    EventType.PRODUCT_LAUNCH: ["Company unveils new flagship product launch", "New product line launch"],
    EventType.ANALYST_MEET: ["Analyst meet on growth strategy", "Investor & analyst meet"],
    EventType.CORPORATE_ACTION: ["Board declares dividend", "Announces bonus issue"],
    EventType.CONFERENCE: ["Participates in industry conference", "Annual investor conference"],
}


def generate_events(symbols: List[str], start: datetime, days: int = 15,
                    seed: int = 7, density: float = 0.25) -> List[MarketEvent]:
    """Sprinkle events across the window; ~``density`` events/symbol/period."""
    rng = random.Random(seed)
    out: List[MarketEvent] = []
    types = list(_HEADLINES.keys())
    for i, sym in enumerate(symbols):
        n = max(1, int(density * days))
        for k in range(n):
            day_offset = rng.randint(0, max(1, days - 1))
            et = rng.choice(types)
            # Events usually land mid-session or just before open.
            hh = rng.choice([9, 10, 11, 13, 14, 16])
            mm = rng.choice([0, 15, 30, 45])
            event_time = datetime.combine(
                (start + timedelta(days=day_offset)).date(), time(hh, mm)
            )
            headline = rng.choice(_HEADLINES[et])
            out.append(MarketEvent(
                event_id=f"syn-{sym}-{k}-{day_offset}-{hh}{mm}",
                source="synthetic",
                company_name=sym,
                symbol=sym,
                sector=sector_of(sym),
                event_type=et,
                headline=headline,
                event_time=event_time,
                effective_date=event_time.date(),
            ))
    out.sort(key=lambda e: e.event_time)
    return out
