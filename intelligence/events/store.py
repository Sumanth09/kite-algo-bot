"""Event history store — persistence for backtesting and auditability.

Events are appended to ``data/events/event_history.jsonl`` and can be queried by
symbol and time window. The same store also persists event-derived features so a
backtest replays exactly what a live session saw. In-memory indexing keeps
lookups O(events-per-symbol).
"""
from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from intelligence.events.schema import MarketEvent
from utils.logger import get_logger

logger = get_logger("event_store")

_DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "events"


class EventStore:
    def __init__(self, history_file: Optional[str] = None, persist: bool = True):
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.persist = persist
        self.path = Path(history_file) if history_file else _DATA_DIR / "event_history.jsonl"
        self._by_symbol: Dict[str, List[MarketEvent]] = {}
        self._seen_ids: set[str] = set()
        self._feature_path = _DATA_DIR / "event_features.jsonl"

    # ------------------------------------------------------------------
    def add(self, event: MarketEvent, write: bool = True) -> bool:
        """Add an event (dedup by id). Returns True if newly added."""
        if event.event_id in self._seen_ids:
            return False
        self._seen_ids.add(event.event_id)
        bucket = self._by_symbol.setdefault(event.symbol.upper(), [])
        bucket.append(event)
        bucket.sort(key=lambda e: e.event_time)
        if write and self.persist:
            self._append(self.path, event.to_row())
        return True

    def add_many(self, events: List[MarketEvent]) -> int:
        return sum(1 for e in events if self.add(e))

    # ------------------------------------------------------------------
    def for_symbol(self, symbol: str) -> List[MarketEvent]:
        return self._by_symbol.get(symbol.upper(), [])

    def window(self, symbol: str, start: datetime, end: datetime) -> List[MarketEvent]:
        """Events for a symbol with ``start <= event_time <= end``."""
        events = self.for_symbol(symbol)
        if not events:
            return []
        times = [e.event_time for e in events]
        lo = bisect_left(times, start)
        hi = bisect_right(times, end)
        return events[lo:hi]

    def all_events(self) -> List[MarketEvent]:
        out: List[MarketEvent] = []
        for bucket in self._by_symbol.values():
            out.extend(bucket)
        return sorted(out, key=lambda e: e.event_time)

    # ------------------------------------------------------------------
    def record_feature(self, payload: Dict) -> None:
        """Persist an event-derived feature snapshot for a trade decision."""
        if not self.persist:
            return
        self._append(self._feature_path, {"ts": datetime.now().isoformat(), **payload})

    def load(self) -> int:
        """Load persisted history back into memory (for backtests/audit)."""
        if not self.path.exists():
            return 0
        count = 0
        for line in self.path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                self.add(MarketEvent.from_row(json.loads(line)), write=False)
                count += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("Skipping bad event row: %s", exc)
        logger.info("Loaded %d events from %s", count, self.path)
        return count

    @staticmethod
    def _append(path: Path, payload: Dict) -> None:
        with path.open("a") as fh:
            fh.write(json.dumps(payload, default=str) + "\n")
