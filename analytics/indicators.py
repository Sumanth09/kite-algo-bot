"""Vectorised technical indicators built on pandas.

All functions are pure and operate on OHLCV DataFrames whose columns are
``open, high, low, close, volume`` with a DatetimeIndex. They never mutate the
input frame.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50.0)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    ranges = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = true_range(df)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def vwap(df: pd.DataFrame) -> pd.Series:
    """Intraday VWAP, reset each calendar day."""
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = typical * df["volume"]
    grouper = df.index.normalize()
    cum_pv = pv.groupby(grouper).cumsum()
    cum_vol = df["volume"].groupby(grouper).cumsum().replace(0.0, np.nan)
    return (cum_pv / cum_vol).ffill()


def rolling_vwap_bands(df: pd.DataFrame, mult: float = 1.0) -> pd.DataFrame:
    """VWAP plus intraday standard-deviation bands."""
    vw = vwap(df)
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    grouper = df.index.normalize()
    dev = (typical - vw)
    std = dev.groupby(grouper).transform(lambda s: s.expanding().std().fillna(0.0))
    return pd.DataFrame(
        {"vwap": vw, "upper": vw + mult * std, "lower": vw - mult * std}
    )


def relative_volume(volume: pd.Series, period: int = 20) -> pd.Series:
    """Current volume divided by its rolling average (a.k.a. RVOL)."""
    avg = volume.rolling(period, min_periods=1).mean()
    return (volume / avg.replace(0.0, np.nan)).fillna(1.0)


def opening_range(df: pd.DataFrame, minutes: int, bar_minutes: int) -> pd.DataFrame:
    """High/low of the first ``minutes`` of each session.

    Returns a per-row frame with ``or_high`` / ``or_low`` broadcast forward.
    """
    bars = max(1, minutes // bar_minutes)
    out = pd.DataFrame(index=df.index, columns=["or_high", "or_low"], dtype=float)
    for _, day in df.groupby(df.index.normalize()):
        window = day.iloc[:bars]
        out.loc[day.index, "or_high"] = window["high"].max()
        out.loc[day.index, "or_low"] = window["low"].min()
    return out


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    macd_line = ema(close, fast) - ema(close, slow)
    signal_line = ema(macd_line, signal)
    return pd.DataFrame(
        {"macd": macd_line, "signal": signal_line, "hist": macd_line - signal_line}
    )


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average Directional Index — trend-strength gauge (0..100)."""
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(df)
    atr_ = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    plus_di = 100 * pd.Series(plus_dm, index=df.index).ewm(
        alpha=1 / period, adjust=False
    ).mean() / atr_.replace(0.0, np.nan)
    minus_di = 100 * pd.Series(minus_dm, index=df.index).ewm(
        alpha=1 / period, adjust=False
    ).mean() / atr_.replace(0.0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().fillna(0.0)
