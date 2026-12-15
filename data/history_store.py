"""Persistent OHLCV cache for repeatable backtests.

Candles are stored locally in SQLite on the deployment's persistent volume.
The cache is keyed by symbol + interval + timestamp and safely upserts refreshed
bars, so downloading overlapping ranges does not create duplicates.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from contextlib import closing
from typing import Dict, Iterable, Optional

import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DB = _ROOT / "data" / "cache" / "historical.sqlite3"
_COLUMNS = ["open", "high", "low", "close", "volume"]


class HistoricalDataStore:
    def __init__(self, path: str | Path = _DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with closing(self._connect()) as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    source TEXT NOT NULL DEFAULT 'upstox',
                    PRIMARY KEY (symbol, interval, timestamp)
                )
            """)
            con.execute("CREATE INDEX IF NOT EXISTS idx_candles_range ON candles(interval, timestamp, symbol)")
            con.commit()

    def _connect(self):
        con = sqlite3.connect(str(self.path), timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    def save_frame(self, symbol: str, interval: str, frame: pd.DataFrame,
                   source: str = "upstox") -> int:
        if frame is None or frame.empty:
            return 0
        df = frame.copy()
        df.index = pd.to_datetime(df.index)
        missing = [c for c in _COLUMNS if c not in df.columns]
        if missing:
            raise ValueError(f"{symbol}: missing OHLCV columns: {', '.join(missing)}")
        rows = []
        for ts, row in df[_COLUMNS].iterrows():
            stamp = pd.Timestamp(ts)
            if stamp.tzinfo is not None:
                stamp = stamp.tz_convert("Asia/Kolkata").tz_localize(None)
            rows.append((symbol, interval, stamp.isoformat(sep=" "), *[float(row[c]) for c in _COLUMNS], source))
        sql = """INSERT INTO candles
            (symbol, interval, timestamp, open, high, low, close, volume, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, interval, timestamp) DO UPDATE SET
              open=excluded.open, high=excluded.high, low=excluded.low,
              close=excluded.close, volume=excluded.volume, source=excluded.source"""
        with self._lock, closing(self._connect()) as con:
            con.executemany(sql, rows)
            con.commit()
        return len(rows)

    def load(self, symbol: str, interval: str,
             start: Optional[datetime] = None,
             end: Optional[datetime] = None) -> pd.DataFrame:
        clauses = ["symbol=?", "interval=?"]
        params: list = [symbol, interval]
        if start is not None:
            clauses.append("timestamp>=?")
            params.append(pd.Timestamp(start).isoformat(sep=" "))
        if end is not None:
            clauses.append("timestamp<=?")
            params.append(pd.Timestamp(end).isoformat(sep=" "))
        sql = "SELECT timestamp, open, high, low, close, volume FROM candles WHERE " + " AND ".join(clauses) + " ORDER BY timestamp"
        with self._lock, closing(self._connect()) as con:
            rows = con.execute(sql, params).fetchall()
        if not rows:
            return pd.DataFrame(columns=_COLUMNS)
        df = pd.DataFrame(rows, columns=["timestamp"] + _COLUMNS)
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        return df.set_index("timestamp")[_COLUMNS]

    def load_universe(self, symbols: Iterable[str], interval: str,
                      start: Optional[datetime] = None,
                      end: Optional[datetime] = None) -> Dict[str, pd.DataFrame]:
        result = {}
        for symbol in symbols:
            frame = self.load(symbol, interval, start, end)
            if not frame.empty:
                result[symbol] = frame
        return result

    def summary(self) -> dict:
        with self._lock, closing(self._connect()) as con:
            rows = con.execute("""
                SELECT symbol, interval, COUNT(*), MIN(timestamp), MAX(timestamp),
                       SUM(CASE WHEN volume > 0 THEN 1 ELSE 0 END)
                FROM candles GROUP BY symbol, interval ORDER BY interval, symbol
            """).fetchall()
            total = con.execute("SELECT COUNT(*) FROM candles").fetchone()[0]
        try:
            display_path = str(self.path.relative_to(_ROOT))
        except ValueError:
            display_path = str(self.path)
        return {
            "total_candles": int(total),
            "datasets": [
                {"symbol": r[0], "interval": r[1], "candles": int(r[2]),
                 "from": r[3], "to": r[4], "nonzero_volume_candles": int(r[5])}
                for r in rows
            ],
            "database_path": display_path,
            "storage": "SQLite persistent volume",
        }
