"""Synthetic intraday OHLCV generator.

Lets you run backtests/paper sessions with zero external data — useful for smoke
tests, demos and CI. Produces realistic-ish minute bars with intraday trend,
volatility clustering and volume. NOT a substitute for real market data when
validating a strategy for deployment.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Dict, List

import numpy as np
import pandas as pd

from utils.market_calendar import MARKET_CLOSE, MARKET_OPEN, is_trading_day


def _session_minutes(day: datetime) -> List[datetime]:
    start = datetime.combine(day.date(), MARKET_OPEN)
    end = datetime.combine(day.date(), MARKET_CLOSE)
    out, t = [], start
    while t < end:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def generate_symbol(
    symbol: str,
    start: datetime,
    days: int = 10,
    base_price: float = 1000.0,
    seed: int = 0,
    vol: float = 0.0009,
) -> pd.DataFrame:
    rng = np.random.default_rng(abs(hash(symbol)) % (2**32) + seed)
    rows = []
    price = base_price
    d = start
    made = 0
    while made < days:
        if not is_trading_day(d.date()):
            d += timedelta(days=1)
            continue
        # Small overnight gap.
        price *= 1 + rng.normal(0, 0.004)
        drift = rng.normal(0, 0.00004)  # gentle intraday trend bias
        for ts in _session_minutes(d):
            ret = rng.normal(drift, vol)
            new_price = max(1.0, price * (1 + ret))
            hi = max(price, new_price) * (1 + abs(rng.normal(0, vol / 2)))
            lo = min(price, new_price) * (1 - abs(rng.normal(0, vol / 2)))
            volume = float(rng.integers(1000, 20000))
            rows.append({"date": ts, "open": price, "high": hi,
                         "low": lo, "close": new_price, "volume": volume})
            price = new_price
        made += 1
        d += timedelta(days=1)
    df = pd.DataFrame(rows).set_index("date")
    return df


def generate_universe(symbols: List[str], start: datetime, days: int = 10) -> Dict[str, pd.DataFrame]:
    prices = {"NIFTY 50": 22000.0, "NIFTY BANK": 48000.0}
    return {
        sym: generate_symbol(sym, start, days,
                             base_price=prices.get(sym, 1000.0 + (i * 137) % 2500),
                             seed=i)
        for i, sym in enumerate(symbols)
    }


# Base prices for intermarket driver proxies (synthetic only).
_DRIVER_BASES = {
    "USDINR": 83.0, "CRUDEOIL": 6800.0, "GOLD": 62000.0, "SILVER": 74000.0,
    "NATURALGAS": 230.0, "INDIAVIX": 14.0, "GLOBAL_EQ": 5000.0, "IN10Y": 7.1,
}


def generate_drivers(start: datetime, days: int = 10,
                     drivers: List[str] | None = None) -> Dict[str, pd.DataFrame]:
    """Generate synthetic intraday series for intermarket driver assets."""
    drivers = drivers or list(_DRIVER_BASES.keys())
    out: Dict[str, pd.DataFrame] = {}
    for i, name in enumerate(drivers):
        base = _DRIVER_BASES.get(name, 100.0)
        # Currencies/yields/VIX move less than commodities; scale vol accordingly.
        vol = 0.0004 if name in ("USDINR", "IN10Y") else 0.0012
        out[name] = generate_symbol(name, start, days, base_price=base,
                                    seed=1000 + i, vol=vol)
    return out


# ------------------------------ Daily bars (swing) ------------------------------
def generate_symbol_daily(
    symbol: str, start: datetime, days: int = 250, base_price: float = 1000.0,
    seed: int = 0, vol: float = 0.015,
) -> pd.DataFrame:
    """One OHLCV bar per trading day (for swing backtests)."""
    rng = np.random.default_rng(abs(hash(symbol)) % (2**32) + seed)
    rows = []
    price = base_price
    d = start
    made = 0
    # Gentle regime drift that slowly flips sign, so trends and ranges both appear.
    while made < days:
        if not is_trading_day(d.date()):
            d += timedelta(days=1)
            continue
        drift = 0.0006 * np.sin(made / 18.0)
        ret = rng.normal(drift, vol)
        new_price = max(1.0, price * (1 + ret))
        hi = max(price, new_price) * (1 + abs(rng.normal(0, vol / 2)))
        lo = min(price, new_price) * (1 - abs(rng.normal(0, vol / 2)))
        volume = float(rng.integers(100_000, 2_000_000))
        ts = datetime.combine(d.date(), time(9, 15))
        rows.append({"date": ts, "open": price, "high": hi,
                     "low": lo, "close": new_price, "volume": volume})
        price = new_price
        made += 1
        d += timedelta(days=1)
    return pd.DataFrame(rows).set_index("date")


def generate_universe_daily(symbols: List[str], start: datetime,
                            days: int = 250) -> Dict[str, pd.DataFrame]:
    prices = {"NIFTY 50": 22000.0, "NIFTY BANK": 48000.0}
    return {
        sym: generate_symbol_daily(sym, start, days,
                                   base_price=prices.get(sym, 1000.0 + (i * 137) % 2500),
                                   seed=i)
        for i, sym in enumerate(symbols)
    }


def generate_drivers_daily(start: datetime, days: int = 250,
                           drivers: List[str] | None = None) -> Dict[str, pd.DataFrame]:
    drivers = drivers or list(_DRIVER_BASES.keys())
    out: Dict[str, pd.DataFrame] = {}
    for i, name in enumerate(drivers):
        base = _DRIVER_BASES.get(name, 100.0)
        vol = 0.006 if name in ("USDINR", "IN10Y") else 0.02
        out[name] = generate_symbol_daily(name, start, days, base_price=base,
                                          seed=1000 + i, vol=vol)
    return out
