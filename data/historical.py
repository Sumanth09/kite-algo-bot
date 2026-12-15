"""Historical OHLCV loader.

Two backends:
  * ``UpstoxHistorical`` — pulls candles from Upstox V3 (needs instrument keys).
  * ``CsvHistorical``  — reads local CSVs for backtesting/offline dev.

Both return a tidy pandas DataFrame indexed by timestamp with columns
``open, high, low, close, volume``.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote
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


class UpstoxHistorical:
    """Fetch Upstox V3 candles using the official instrument_key."""
    def __init__(self, access_token: str, instruments: InstrumentMaster):
        self.access_token=access_token
        self.instruments=instruments

    def load(self, symbol: str, start: datetime, end: datetime,
             interval: str = "minute") -> pd.DataFrame:
        import requests
        key=self.instruments.token(symbol)
        if not isinstance(key,str) or "|" not in key:
            logger.warning("No Upstox instrument key for %s",symbol)
            return pd.DataFrame(columns=_COLUMNS)
        units={"minute":("minutes","1"),"3minute":("minutes","3"),
          "5minute":("minutes","5"),"10minute":("minutes","10"),
          "15minute":("minutes","15"),"30minute":("minutes","30"),
          "60minute":("hours","1"),"day":("days","1")}
        unit,period=units.get(interval,("minutes","1"))
        url=f"https://api.upstox.com/v3/historical-candle/{quote(key,safe='')}/{unit}/{period}/{end:%Y-%m-%d}/{start:%Y-%m-%d}"
        try:
            response=requests.get(url,headers={"Accept":"application/json",
              "Authorization":f"Bearer {self.access_token}"},timeout=20)
            response.raise_for_status()
            candles=response.json().get("data",{}).get("candles",[])
            if not candles: return pd.DataFrame(columns=_COLUMNS)
            df=pd.DataFrame(candles,columns=["date","open","high","low","close","volume","oi"])
            return _tidy(df.drop(columns=["oi"],errors="ignore"))
        except Exception as exc:
            logger.error("Upstox historical fetch failed for %s: %s",symbol,exc)
            return pd.DataFrame(columns=_COLUMNS)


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
