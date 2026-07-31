"""CSV event connector — offline, deterministic, backtest-friendly.

Reads events from a CSV whose columns match ``MarketEvent`` fields. This is the
primary source for backtests and for feeding a known event calendar without
depending on a live API. Example header:

    event_id,source,company_name,symbol,sector,event_type,headline,
    event_time,effective_date,severity_score,relevance_score,sentiment_bias,confidence
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import List, Optional

from intelligence.events.connectors.base import EventConnector
from intelligence.events.schema import MarketEvent
from utils.logger import get_logger

logger = get_logger("event.csv")


class CsvEventConnector(EventConnector):
    name = "csv"

    def __init__(self, path: str):
        self.path = Path(path)

    def fetch(self, symbols: Optional[List[str]] = None) -> List[MarketEvent]:
        if not self.path.exists():
            logger.info("No event CSV at %s (skipping).", self.path)
            return []
        wanted = {s.upper() for s in symbols} if symbols else None
        out: List[MarketEvent] = []
        with self.path.open() as fh:
            for row in csv.DictReader(fh):
                try:
                    ev = MarketEvent.from_row(row)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Bad event CSV row skipped: %s", exc)
                    continue
                if wanted and ev.symbol.upper() not in wanted:
                    continue
                out.append(ev)
        logger.info("CSV connector loaded %d events from %s", len(out), self.path)
        return out
