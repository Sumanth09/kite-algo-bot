"""Historical OHLCV loader.

Two backends:
  * ``KiteHistorical`` — pulls candles from Kite Connect (needs a token map).
  * ``CsvHistorical``  — reads local CSVs for backtesting/offline dev.

Both return a tidy pandas DataFrame indexed by timestamp with columns
``open, high, low, close, volume``.
"""
from __future__ import annotations

from pathlib import Path
from datetime import datetime
from typing import Dict, Optional

import pandas as pd

from data.instruments import InstrumentMaster
from utils.helpers import retry_with_backoff
from utils.logger import get_logger

logger = get_logger("historical")

_COLUMNS = ["open", "high", "low", "close", "volume"]


def _tidy(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date")
    df.index = pd.to_datetime(df.index)
    df = df[[c for c in _COLUMNS if c in df.columns]].astype(float)
    return df.sort_index()


class CsvHistorical:
    """Load ``<data_dir>/<symbol>.csv`` files for backtesting."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)

    def load(self, symbol: str, start: Optional[datetime] = None,
             end: Optional[datetime] = None) -> pd.DataFrame:
        path = self.data_dir / f"{symbol}.csv"
        if not path.exists():
            logger.warning("No CSV for %s at %s", symbol, path)
            return pd.DataFrame(columns=_COLUMNS)
        df = _tidy(pd.read_csv(path))
        if start is not None:
            df = df[df.index >= pd.Timestamp(start)]
        if end is not None:
            df = df[df.index <= pd.Timestamp(end)]
        return df


class KiteHistorical:
    """Fetch candles from Kite Connect."""

    def __init__(self, kite, instruments: InstrumentMaster):
        self._kite = kite
        self._instruments = instruments

    def load(self, symbol: str, start: datetime, end: datetime,
             interval: str = "minute") -> pd.DataFrame:
        token = self._instruments.token(symbol)
        if token is None:
            logger.warning("No instrument token for %s", symbol)
            return pd.DataFrame(columns=_COLUMNS)
        try:
            raw = retry_with_backoff(
                lambda: self._kite._kite.historical_data(  # noqa: SLF001
                    token, start, end, interval
                ),
                retries=3,
                on_error=lambda n, e: logger.warning("hist retry %d: %s", n, e),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Historical fetch failed for %s: %s", symbol, exc)
            return pd.DataFrame(columns=_COLUMNS)
        return _tidy(pd.DataFrame(raw))


def load_universe(loader, symbols, start, end, interval="minute") -> Dict[str, pd.DataFrame]:
    """Convenience: load a whole universe into a symbol -> DataFrame map."""
    out: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        try:
            df = loader.load(sym, start, end, interval) if hasattr(loader, "token") \
                else loader.load(sym, start, end)
        except TypeError:
            df = loader.load(sym, start, end)
        if not df.empty:
            out[sym] = df
    return out
