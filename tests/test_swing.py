"""Tests for swing trading style + style-aware wiring."""
from __future__ import annotations

from datetime import datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from config.settings import load_config
from execution.position_manager import build_position_manager
from strategies import build_strategies
from strategies.base import StrategyContext
from strategies.swing import SwingBreakout, SwingMomentum, SwingPullback
from utils.types import ExitReason, Position, ProductType, Side


def _daily_uptrend(n=120, base=100.0):
    idx = pd.date_range("2024-01-01 09:15", periods=n, freq="1D")
    close = base * (1 + np.linspace(0, 0.6, n)) + np.sin(np.arange(n) / 5) * 1.5
    high = close + 1.0
    low = close - 1.0
    vol = np.full(n, 500000.0)
    return pd.DataFrame({"open": close, "high": high, "low": low,
                         "close": close, "volume": vol}, index=idx)


def test_build_strategies_filters_by_style():
    cfg = {
        "orb": {"enabled": True, "params": {}},
        "swing_pullback": {"enabled": True, "params": {}},
        "swing_breakout": {"enabled": True, "params": {}},
    }
    intraday = [s.name for s in build_strategies(cfg, "intraday")]
    swing = [s.name for s in build_strategies(cfg, "swing")]
    assert intraday == ["orb"]
    assert set(swing) == {"swing_pullback", "swing_breakout"}


def test_swing_strategies_are_swing_style():
    for cls in (SwingPullback, SwingBreakout, SwingMomentum):
        assert cls.styles == ("swing",)


def test_swing_breakout_produces_valid_signal():
    df = _daily_uptrend()
    # Force a clean new high with volume on the last bar.
    df.iloc[-1, df.columns.get_loc("close")] = df["high"].iloc[:-1].max() + 3
    df.iloc[-1, df.columns.get_loc("high")] = df["high"].iloc[:-1].max() + 3.2
    df.iloc[-1, df.columns.get_loc("volume")] = df["volume"].mean() * 3
    strat = SwingBreakout(params={"lookback": 20, "min_rvol": 1.2})
    ctx = StrategyContext(symbol="X", now=df.index[-1].to_pydatetime(), df=df)
    sig = strat.generate_signal(ctx)
    assert sig is not None
    assert sig.stop_loss < sig.entry_price < sig.target
    assert sig.features["time_of_day"] == 1.0  # swing neutralises time-of-day


def test_swing_config_sets_cnc_and_no_intraday(tmp_path):
    cfg = load_config(cli_overrides={"style": "swing"})
    assert cfg.style == "swing"
    assert cfg.intraday is False
    assert cfg.execution.product is ProductType.CNC
    assert cfg.bar_interval == "day"


def test_position_manager_swing_skips_square_off():
    cfg = load_config(cli_overrides={"style": "swing"})
    pm = build_position_manager(cfg)
    assert pm.intraday is False
    pos = Position(symbol="X", side=Side.BUY, quantity=10, entry_price=100,
                   stop_loss=95, target=115, strategy="swing_breakout",
                   product=ProductType.CNC, entry_time=datetime.now())
    pm.add(pos)
    # 15:25 would be a square-off time intraday; swing must NOT square off.
    afternoon = datetime.combine(datetime.now().date(), time(15, 25))
    reason = pm.evaluate_exit(pos, price=101.0, now=afternoon)
    assert reason is None


def test_position_manager_intraday_still_squares_off():
    cfg = load_config(cli_overrides={"style": "intraday"})
    pm = build_position_manager(cfg)
    assert pm.intraday is True
    pos = Position(symbol="X", side=Side.BUY, quantity=10, entry_price=100,
                   stop_loss=95, target=115, strategy="orb",
                   product=ProductType.MIS, entry_time=datetime.now())
    pm.add(pos)
    afternoon = datetime.combine(datetime.now().date(), time(15, 25))
    reason = pm.evaluate_exit(pos, price=101.0, now=afternoon)
    assert reason is ExitReason.SQUARE_OFF
