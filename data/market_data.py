"""Live market-data engine.

Aggregates Upstox quote updates into fixed-interval OHLCV candles and maintains
a rolling DataFrame per symbol. Strategies consume completed candles via
``get_frame``; the execution layer consumes ticks via ``last_price``.

The ticker runs in its own thread. On disconnect it flags ``connected=False``
so the engine's API kill switch can react.
"""
from __future__ import annotations

import threading
import time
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
        # All candle timestamps are stored as naive IST. Never rely on the
        # container's local timezone (Bot-Hosting may run in UTC/EET).
        from zoneinfo import ZoneInfo
        ist = ZoneInfo("Asia/Kolkata")
        aware_ts = ts.replace(tzinfo=ist) if ts.tzinfo is None else ts.astimezone(ist)
        epoch = int(aware_ts.timestamp())
        floored = epoch - (epoch % self.interval)
        return datetime.fromtimestamp(floored, ist).replace(tzinfo=None)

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
        df = pd.DataFrame(rows)
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
        df = df.dropna(subset=["timestamp"]).set_index("timestamp")
        # Guarantee a DatetimeIndex even if a mixed source supplied Python
        # datetime objects rather than pandas Timestamp objects.
        df.index = pd.DatetimeIndex(df.index)
        return df[["open", "high", "low", "close", "volume"]]


class MarketDataEngine:
    """Owns the Upstox quote poller and per-symbol aggregators."""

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
        self._token_symbol: Dict[str, str] = {}
        self._stop_event = threading.Event()
        self._last_feed_ts: Dict[str, int] = {}
        self._last_cumulative_volume: Dict[str, float] = {}
        self.live_ticks_received = 0
        self.unmapped_quote_rows = 0
        self.last_poll_rows = 0
        self.last_poll_at = None
        self.last_poll_monotonic = None
        self.last_live_tick_at = None
        self.last_live_tick_symbol = None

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
        # itertuples avoids the substantial per-row Series allocation of iterrows
        # when warming hundreds of NIFTY 500 symbols at session startup.
        for row in df.itertuples():
            ts = row.Index
            if hasattr(ts, "to_pydatetime"):
                ts = ts.to_pydatetime()
            # Historical candles arrive timezone-aware (IST), while live polling
            # timestamps are normalized to naive IST for the candle engine.
            if getattr(ts, "tzinfo", None) is not None:
                from zoneinfo import ZoneInfo
                ts = ts.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
            agg._bars.append({  # noqa: SLF001 controlled seeding
                "timestamp": ts,
                "open": float(row.open), "high": float(row.high),
                "low": float(row.low), "close": float(row.close),
                "volume": float(row.volume),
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
    def start_live(self, access_token: str) -> None:
        """Poll Upstox LTP quotes in a background thread and feed the same candle engine."""
        import requests
        keys = list(self._token_symbol)
        if not keys:
            raise RuntimeError("No Upstox instrument keys are registered.")
        self._stop_event.clear()
        session = requests.Session()
        session.headers.update({"Accept": "application/json", "Authorization": f"Bearer {access_token}"})
        def poll():
            # Upstox V3 accepts up to 500 instrument keys per LTP request.
            # Use at most two requests for the 502-symbol universe and keep
            # polling comfortably below the documented request-rate ceiling.
            batches = [keys[i:i + 500] for i in range(0, len(keys), 500)]
            while not self._stop_event.is_set():
                successful_batches = 0
                failed_batches = 0
                cycle_rows = 0
                from zoneinfo import ZoneInfo
                now = datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
                for batch in batches:
                    if self._stop_event.is_set():
                        break
                    try:
                        response = session.get(
                            "https://api.upstox.com/v3/market-quote/quotes",
                            params={"instrument_key": ",".join(batch)}, timeout=12)
                        response.raise_for_status()
                        rows = (response.json() or {}).get("data", {})
                        successful_batches += 1
                        cycle_rows += len(rows)
                        for key, row in rows.items():
                            # Upstox V3 LTP response keys are labels such as
                            # NSE_EQ:RELIANCE, not the NSE_EQ|ISIN instrument key.
                            # The canonical instrument_token is returned in each row.
                            instrument_key = row.get("instrument_token")
                            sym = self._token_symbol.get(instrument_key) or self._token_symbol.get(key)
                            if not sym:
                                self.unmapped_quote_rows += 1
                                continue
                            price = float(row.get("last_price") or 0)
                            if price <= 0: continue
                            # Quotes V3 returns a server timestamp and cumulative
                            # day volume. Convert timestamps to naive IST and feed
                            # only the incremental volume since the prior poll.
                            raw_ts = row.get("timestamp")
                            ts = pd.Timestamp(raw_ts) if raw_ts else pd.Timestamp(now)
                            if ts.tzinfo is not None:
                                ts = ts.tz_convert("Asia/Kolkata").tz_localize(None)
                            ts = ts.to_pydatetime()
                            cumulative_volume = float(row.get("volume") or 0)
                            previous_volume = self._last_cumulative_volume.get(sym)
                            vol = (max(0.0, cumulative_volume - previous_volume)
                                   if previous_volume is not None else 0.0)
                            self._last_cumulative_volume[sym] = cumulative_volume
                            self.ingest_tick(sym, price, vol, ts)
                            self.live_ticks_received += 1
                            self.last_live_tick_at = ts.isoformat(timespec="seconds")
                            self.last_live_tick_symbol = sym
                    except Exception as exc:
                        failed_batches += 1
                        logger.warning("Upstox quote batch failed (%d keys): %s", len(batch), exc)
                self.connected = successful_batches > 0 and not self._stop_event.is_set()
                self.last_poll_rows = cycle_rows
                self.last_poll_at = now.isoformat(timespec="seconds")
                # Monotonic time avoids UTC/IST and naive/aware clock drift.
                self.last_poll_monotonic = time.monotonic()
                if failed_batches:
                    logger.warning("Upstox quote polling cycle: %d/%d batches succeeded.",
                                   successful_batches, len(batches))
                self._stop_event.wait(2.0)
        self._ticker = threading.Thread(target=poll, name="upstox-market-data", daemon=True)
        self._ticker.start()
        logger.info("Upstox live quote polling started for %d instruments.", len(keys))

    def stop(self) -> None:
        self._stop_event.set()
        if self._ticker is not None and hasattr(self._ticker, "join"):
            self._ticker.join(timeout=3)
        self.connected = False
