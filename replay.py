"""Offline tick replayer for paper mode.

Feeds historical/synthetic bars into a live ``MarketDataEngine`` as if they were
real-time ticks, driving the full orchestrator pipeline without a broker
connection. Each bar is pushed as four sub-ticks (O/H/L/C) so intrabar stops and
targets can trigger realistically.

Supports paced playback (``delay`` between bars), a ``should_stop`` callback for
clean cancellation from the web UI, and an ``on_progress`` callback so a
dashboard can show how far the replay has run.
"""
from __future__ import annotations

import time as _time
from typing import Callable, Dict, Optional

import pandas as pd

from data.market_data import MarketDataEngine
from utils.logger import get_logger

logger = get_logger("replay")


class ReplayFeeder:
    def __init__(self, md: MarketDataEngine, data: Dict[str, pd.DataFrame],
                 warmup: int = 60, delay: float = 0.0,
                 should_stop: Optional[Callable[[], bool]] = None,
                 on_progress: Optional[Callable[[float], None]] = None):
        self.md = md
        self.data = data
        self.warmup = warmup
        self.delay = delay
        self.should_stop = should_stop
        self.on_progress = on_progress

    def run(self) -> None:
        # Merge all bars into one chronological stream.
        events = []
        for symbol, df in self.data.items():
            start = df.index[self.warmup] if len(df) > self.warmup else df.index[0]
            for ts, row in df.loc[start:].iterrows():
                events.append((ts, symbol, row))
        events.sort(key=lambda e: e[0])
        total = max(1, len(events))
        logger.info("Replaying %d bars...", total)

        for i, (ts, symbol, row) in enumerate(events):
            if self.should_stop is not None and self.should_stop():
                logger.info("Replay stopped early at %d/%d.", i, total)
                break
            ts_py = ts.to_pydatetime()
            vol = float(row["volume"])
            # O -> H -> L -> C intrabar path (volume split across sub-ticks).
            for px in (row["open"], row["high"], row["low"], row["close"]):
                self.md.ingest_tick(symbol, float(px), vol / 4.0, ts_py)
            if self.on_progress is not None and i % 25 == 0:
                self.on_progress(i / total)
            if self.delay:
                _time.sleep(self.delay)
        if self.on_progress is not None:
            self.on_progress(1.0)
        logger.info("Replay complete.")
