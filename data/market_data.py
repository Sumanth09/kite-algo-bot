"""Live market-data engine.

Aggregates Kite WebSocket ticks into fixed-interval OHLCV candles and maintains
a rolling DataFrame per symbol. Strategies consume completed candles via
``get_frame``; the execution layer consumes ticks via ``last_price``.

The ticker runs in its own thread. On disconnect it flags ``connected=False``
so the engine's API kill switch can react.
"""
from __future__ import annotations

import threading
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Callable, Deque, Dict, List, Optional

import pandas as pd

from data.instruments import InstrumentMaster
from utils.logger import get_logger

logger = get_logger("market_data")

_INTERVAL_SECONDS = {
    "minute": 60, "3minute": 180, "5minute": 300,
    "10minute": 600, "15minute": 900, "30minute": 1800,
    "60minute": 3600, "day": 86400,
}


class CandleAggregator:
    """Builds candles for one symbol from a tick stream."""

    def __init__(self, symbol: str, interval_seconds: int, maxlen: int = 500):
        self.symbol = symbol
        self.interval = interval_seconds
        self._bars: Deque[dict] = deque(maxlen=maxlen)
        self._cur: Optional[dict] = None

    def _bucket(self, ts: datetime) -> datetime:
        epoch = int(ts.timestamp())
        floored = epoch - (epoch % self.interval)
        return datetime.fromtimestamp(floored)

    def add_tick(self, price: float, volume: float, ts: datetime) -> Optional[dict]:
        """Add a tick; returns a completed bar dict when a bucket closes."""
        bucket = self._bucket(ts)
        completed = None
        if self._cur is None:
            self._cur = self._new_bar(bucket, price, volume)
        elif bucket > self._cur["timestamp"]:
            completed = self._cur
            self._bars.append(completed)
            self._cur = self._new_bar(bucket, price, volume)
        else:
            c = self._cur
            c["high"] = max(c["high"], price)
            c["low"] = min(c["low"], price)
            c["close"] = price
            c["volume"] += volume
        return completed

    @staticmethod
    def _new_bar(ts: datetime, price: float, volume: float) -> dict:
        return {"timestamp": ts, "open": price, "high": price,
                "low": price, "close": price, "volume": volume}

    def frame(self, include_forming: bool = False) -> pd.DataFrame:
        rows = list(self._bars)
        if include_forming and self._cur is not None:
            rows = rows + [self._cur]
        if not rows:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        df = pd.DataFrame(rows).set_index("timestamp")
        return df[["open", "high", "low", "close", "volume"]]


class MarketDataEngine:
    """Owns the Kite ticker and per-symbol aggregators."""

    def __init__(self, interval: str, instruments: InstrumentMaster, seed_maxlen: int = 500):
        self.interval = interval
        self.interval_seconds = _INTERVAL_SECONDS.get(interval, 60)
        self._instruments = instruments
        self._aggs: Dict[str, CandleAggregator] = {}
        self._last_price: Dict[str, float] = {}
        self._on_bar_cbs: List[Callable[[str, dict], None]] = []
        self._on_tick_cbs: List[Callable[[str, float], None]] = []
        self._lock = threading.Lock()
        self._maxlen = seed_maxlen
        self.connected = False
        self._ticker = None
        self._token_symbol: Dict[int, str] = {}

    # ---------- registration ----------
    def register_symbols(self, symbols: List[str]) -> None:
        for sym in symbols:
            self._aggs.setdefault(
                sym, CandleAggregator(sym, self.interval_seconds, self._maxlen)
            )
            tok = self._instruments.token(sym)
            if tok is not None:
                self._token_symbol[tok] = sym

    def seed_history(self, symbol: str, df: pd.DataFrame) -> None:
        """Warm the aggregator with historical bars so indicators are ready."""
        agg = self._aggs.setdefault(
            symbol, CandleAggregator(symbol, self.interval_seconds, self._maxlen)
        )
        for ts, row in df.iterrows():
            agg._bars.append({  # noqa: SLF001 controlled seeding
                "timestamp": ts.to_pydatetime(),
                "open": float(row["open"]), "high": float(row["high"]),
                "low": float(row["low"]), "close": float(row["close"]),
                "volume": float(row["volume"]),
            })
        if not df.empty:
            self._last_price[symbol] = float(df["close"].iloc[-1])

    def on_bar(self, cb: Callable[[str, dict], None]) -> None:
        self._on_bar_cbs.append(cb)

    def on_tick(self, cb: Callable[[str, float], None]) -> None:
        self._on_tick_cbs.append(cb)

    # ---------- accessors ----------
    def get_frame(self, symbol: str, include_forming: bool = False) -> pd.DataFrame:
        agg = self._aggs.get(symbol)
        return agg.frame(include_forming) if agg else pd.DataFrame()

    def last_price(self, symbol: str) -> Optional[float]:
        return self._last_price.get(symbol)

    # ---------- tick ingestion ----------
    def ingest_tick(self, symbol: str, price: float, volume: float, ts: datetime) -> None:
        """Feed a tick from any source (WebSocket or replay)."""
        with self._lock:
            self._last_price[symbol] = price
            agg = self._aggs.get(symbol)
            if agg is None:
                return
            completed = agg.add_tick(price, volume, ts)
        for cb in self._on_tick_cbs:
            cb(symbol, price)
        if completed is not None:
            for cb in self._on_bar_cbs:
                cb(symbol, completed)

    # ---------- live ticker ----------
    def start_live(self, api_key: str, access_token: str) -> None:
        """Start the Kite WebSocket ticker in FULL mode."""
        try:
            from kiteconnect import KiteTicker
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("kiteconnect required for live data") from exc

        tokens = [t for t in self._token_symbol]
        ticker = KiteTicker(api_key, access_token)

        def on_ticks(ws, ticks):  # noqa: ANN001
            for t in ticks:
                sym = self._token_symbol.get(t.get("instrument_token"))
                if not sym:
                    continue
                price = float(t.get("last_price", 0.0))
                vol = float(t.get("last_traded_quantity", 0) or 0)
                ts = t.get("exchange_timestamp") or datetime.now()
                self.ingest_tick(sym, price, vol, ts)

        def on_connect(ws, response):  # noqa: ANN001
            self.connected = True
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
            logger.info("WebSocket connected; subscribed %d tokens.", len(tokens))

        def on_close(ws, code, reason):  # noqa: ANN001
            self.connected = False
            logger.warning("WebSocket closed: %s %s", code, reason)

        def on_error(ws, code, reason):  # noqa: ANN001
            self.connected = False
            logger.error("WebSocket error: %s %s", code, reason)

        ticker.on_ticks = on_ticks
        ticker.on_connect = on_connect
        ticker.on_close = on_close
        ticker.on_error = on_error
        self._ticker = ticker
        ticker.connect(threaded=True)

    def stop(self) -> None:
        if self._ticker is not None:
            try:
                self._ticker.close()
            except Exception:  # noqa: BLE001
                pass
        self.connected = False
