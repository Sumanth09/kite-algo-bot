"""Intermarket data sources.

An ``IntermarketSource`` supplies recent OHLCV (or at least close) frames for the
driver assets (indices, USDINR, crude, gold, VIX, global proxy, yields). Two
backends:

  * ``FrameIntermarketSource`` — driven by in-memory frames the engine already
    has (backtest / paper replay). Zero external calls.
  * ``UpstoxIntermarketSource``  — pulls quotes/history from Upstox for the drivers
    Upstox actually serves (indices, some currency/commodity proxies). Best-effort;
    missing drivers are simply skipped.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional

import pandas as pd

from utils.logger import get_logger

logger = get_logger("intermarket.source")


class IntermarketSource:
    """Interface: return a {driver: DataFrame(close,...)} snapshot up to ``now``."""

    def snapshot(self, now: Optional[datetime] = None) -> Dict[str, pd.DataFrame]:
        raise NotImplementedError


class FrameIntermarketSource(IntermarketSource):
    """Serve driver frames from an in-memory dict (backtest / replay)."""

    def __init__(self, frames: Dict[str, pd.DataFrame]):
        self._frames = {k: v for k, v in frames.items() if v is not None and not v.empty}

    def update(self, driver: str, df: pd.DataFrame) -> None:
        if df is not None and not df.empty:
            self._frames[driver] = df

    def snapshot(self, now: Optional[datetime] = None) -> Dict[str, pd.DataFrame]:
        if now is None:
            return dict(self._frames)
        out: Dict[str, pd.DataFrame] = {}
        ts = pd.Timestamp(now)
        for driver, df in self._frames.items():
            sliced = df.loc[:ts]
            if not sliced.empty:
                out[driver] = sliced
        return out


class UpstoxIntermarketSource(IntermarketSource):
    """Best-effort live driver data from Upstox for supported instruments.

    ``symbol_map`` maps our canonical driver names to Upstox instrument keys, e.g.
    {"NIFTY 50": "NIFTY 50", "USDINR": "USDINR24JULFUT", ...}. Drivers with no
    mapping (or no data) are skipped — the analyzer degrades gracefully.
    """

    def __init__(self, upstox_historical, symbol_map: Dict[str, str],
                 lookback_days: int = 5, interval: str = "5minute"):
        self._hist = upstox_historical
        self._map = symbol_map
        self._lookback_days = lookback_days
        self._interval = interval
        self._cache: Dict[str, pd.DataFrame] = {}

    def snapshot(self, now: Optional[datetime] = None) -> Dict[str, pd.DataFrame]:
        from datetime import timedelta
        now = now or datetime.now()
        start = now - timedelta(days=self._lookback_days)
        out: Dict[str, pd.DataFrame] = {}
        for driver, tsym in self._map.items():
            try:
                df = self._hist.load(tsym, start, now, self._interval)
                if df is not None and not df.empty:
                    out[driver] = df
                    self._cache[driver] = df
            except Exception as exc:  # noqa: BLE001
                logger.warning("Driver %s (%s) fetch failed: %s", driver, tsym, exc)
                if driver in self._cache:
                    out[driver] = self._cache[driver]
        return out
