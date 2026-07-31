"""Smoke + behaviour tests for strategies and the paper broker."""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from strategies import build_strategies
from strategies.base import StrategyContext
from strategies.orb import OpeningRangeBreakout
from broker.paper_broker import PaperBroker
from utils.types import Order, OrderType, ProductType, Side


def _intraday(trend: float = 0.0, n: int = 60, base: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range("2024-01-02 09:15", periods=n, freq="1min")
    rng = np.random.default_rng(1)
    close = base + np.cumsum(rng.normal(trend, 0.05, size=n))
    high = close + 0.1
    low = close - 0.1
    vol = rng.integers(2000, 8000, size=n).astype(float)
    return pd.DataFrame({"open": close, "high": high, "low": low,
                         "close": close, "volume": vol}, index=idx)


def test_registry_builds_enabled_strategies():
    cfg = {"orb": {"enabled": True, "params": {}},
           "vwap_pullback": {"enabled": False, "params": {}}}
    strats = build_strategies(cfg)
    assert [s.name for s in strats] == ["orb"]


def test_strategy_returns_none_without_enough_bars():
    strat = OpeningRangeBreakout()
    df = _intraday(n=5)
    ctx = StrategyContext(symbol="X", now=df.index[-1].to_pydatetime(), df=df)
    assert strat.generate_signal(ctx) is None


def test_signal_has_valid_stop_and_target_when_produced():
    # Force a strong upward breakout with a volume spike on the last bar.
    df = _intraday(trend=0.15, n=40)
    df.iloc[-1, df.columns.get_loc("volume")] = df["volume"].mean() * 5
    df.iloc[-1, df.columns.get_loc("close")] = df["high"].max() + 2
    df.iloc[-1, df.columns.get_loc("high")] = df["high"].max() + 2.2
    strat = OpeningRangeBreakout(params={"opening_range_minutes": 5, "min_rvol": 1.2})
    ts = df.index[-1].to_pydatetime()
    ctx = StrategyContext(symbol="X", now=ts, df=df)
    sig = strat.generate_signal(ctx)
    if sig is not None:  # setup-dependent, but if it fires it must be well-formed
        assert sig.risk_per_unit > 0
        assert sig.risk_reward > 0
        if sig.side is Side.BUY:
            assert sig.stop_loss < sig.entry_price < sig.target


def test_paper_broker_fills_market_order():
    broker = PaperBroker(starting_margin=1_000_000)
    broker.on_price("X", 100.0)
    order = Order(symbol="X", side=Side.BUY, quantity=10,
                  order_type=OrderType.MARKET, product=ProductType.MIS)
    filled = broker.place_order(order)
    assert filled.status.value == "COMPLETE"
    assert filled.filled_qty == 10
    assert filled.average_price >= 100.0  # buyer pays slippage up


def test_paper_broker_triggers_stop():
    broker = PaperBroker(starting_margin=1_000_000, slippage_pct=0.0)
    broker.on_price("X", 100.0)
    stop = Order(symbol="X", side=Side.SELL, quantity=10, order_type=OrderType.SLM,
                 product=ProductType.MIS, trigger_price=98.0)
    broker.place_order(stop)
    assert broker.order_status(stop.order_id).status.value == "OPEN"
    broker.on_price("X", 97.5)  # breach
    assert broker.order_status(stop.order_id).status.value == "COMPLETE"
