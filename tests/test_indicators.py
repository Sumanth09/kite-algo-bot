"""Unit tests for indicators — correctness and NaN-safety."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from analytics import indicators as ind


@pytest.fixture
def ohlcv() -> pd.DataFrame:
    idx = pd.date_range("2024-01-01 09:15", periods=120, freq="1min")
    rng = np.random.default_rng(42)
    close = 100 + np.cumsum(rng.normal(0, 0.2, size=120))
    high = close + np.abs(rng.normal(0, 0.1, size=120))
    low = close - np.abs(rng.normal(0, 0.1, size=120))
    return pd.DataFrame(
        {"open": close, "high": high, "low": low, "close": close,
         "volume": rng.integers(1000, 5000, size=120)}, index=idx
    )


def test_ema_length_and_finite(ohlcv):
    e = ind.ema(ohlcv["close"], 20)
    assert len(e) == len(ohlcv)
    assert np.isfinite(e.iloc[-1])


def test_rsi_bounds(ohlcv):
    r = ind.rsi(ohlcv["close"], 14)
    assert (r.dropna() >= 0).all() and (r.dropna() <= 100).all()


def test_atr_positive(ohlcv):
    a = ind.atr(ohlcv, 14)
    assert a.iloc[-1] > 0


def test_vwap_between_low_and_high(ohlcv):
    vw = ind.vwap(ohlcv)
    assert ohlcv["low"].min() <= vw.iloc[-1] <= ohlcv["high"].max()


def test_relative_volume_positive(ohlcv):
    rv = ind.relative_volume(ohlcv["volume"], 20)
    assert (rv > 0).all()


def test_adx_range(ohlcv):
    a = ind.adx(ohlcv, 14)
    assert (a.dropna() >= 0).all() and (a.dropna() <= 100).all()
