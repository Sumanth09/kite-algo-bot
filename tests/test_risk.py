"""Risk manager tests — sizing, gates, and kill switches."""
from __future__ import annotations

from datetime import datetime

import pytest

from config.settings import AppConfig, RiskConfig
from risk.risk_manager import RiskManager
from utils.types import Side, Signal


def make_cfg(**risk_over) -> AppConfig:
    cfg = AppConfig()
    cfg.capital = 100_000
    base = RiskConfig().__dict__.copy()
    base.update(risk_over)
    cfg.risk = RiskConfig(**base)
    return cfg


def make_signal(entry=100.0, stop=99.0, target=103.0) -> Signal:
    return Signal(symbol="TEST", side=Side.BUY, strategy="unit",
                  entry_price=entry, stop_loss=stop, target=target,
                  timestamp=datetime(2024, 1, 2, 10, 0))


def test_position_size_scales_with_stop_distance():
    rm = RiskManager(make_cfg(max_risk_per_trade_pct=1.0))  # risk budget ₹1000
    # Stops chosen so notional stays under the 80% deployment cap.
    tight = rm.evaluate(make_signal(entry=100, stop=97, target=110), [], 10_000_000)
    wide = rm.evaluate(make_signal(entry=100, stop=94, target=118), [], 10_000_000)
    assert tight.approved and wide.approved
    # Tighter stop (₹3 risk/unit) -> larger size than wide (₹6 risk/unit).
    assert tight.quantity > wide.quantity
    assert tight.risk_amount <= 1000 + 1e-6


def test_rejects_below_min_rr():
    rm = RiskManager(make_cfg(min_risk_reward=2.0))
    # R:R = 1.0
    d = rm.evaluate(make_signal(entry=100, stop=99, target=101), [], 10_000_000)
    assert not d.approved
    assert "R:R" in d.reason


def test_no_averaging_down_blocks_duplicate_symbol():
    from utils.types import Position, ProductType
    rm = RiskManager(make_cfg())
    pos = Position(symbol="TEST", side=Side.BUY, quantity=10, entry_price=100,
                   stop_loss=99, target=103, strategy="x",
                   product=ProductType.MIS, entry_time=datetime.now())
    d = rm.evaluate(make_signal(), [pos], 10_000_000)
    assert not d.approved and "averaging" in d.reason


def test_daily_loss_kill_switch():
    rm = RiskManager(make_cfg(max_daily_loss_pct=2.0))
    rm.state.realized_pnl = -2500  # -2.5% of 100k
    halt = rm.check_kill_switches(open_pnl=0.0, api_healthy=True)
    assert halt and "Daily loss" in halt


def test_consecutive_loss_breaker():
    rm = RiskManager(make_cfg(max_consecutive_losses=2))
    rm.record_trade_result(-100)
    rm.record_trade_result(-100)
    halt = rm.check_kill_switches(0.0, True)
    assert halt and "Consecutive" in halt


def test_api_health_kill_switch():
    rm = RiskManager(make_cfg())
    halt = rm.check_kill_switches(0.0, api_healthy=False)
    assert halt and "API" in halt


def test_max_open_positions_gate():
    from utils.types import Position, ProductType
    rm = RiskManager(make_cfg(max_open_positions=1))
    pos = Position(symbol="OTHER", side=Side.BUY, quantity=1, entry_price=100,
                   stop_loss=99, target=103, strategy="x",
                   product=ProductType.MIS, entry_time=datetime.now())
    d = rm.evaluate(make_signal(), [pos], 10_000_000)
    assert not d.approved and "open positions" in d.reason


def test_position_size_shrinks_to_remaining_deployment_room():
    from utils.types import Position, ProductType
    rm = RiskManager(make_cfg(max_risk_per_trade_pct=1.0, max_capital_deployed_pct=20.0))
    held = Position(symbol="HELD", side=Side.BUY, quantity=190, entry_price=100,
                    stop_loss=99, target=103, strategy="x", product=ProductType.MIS,
                    entry_time=datetime.now())
    d = rm.evaluate(make_signal(entry=100, stop=99, target=103), [held], 10_000_000)
    assert d.approved and d.quantity == 10
    assert d.quantity * 100 + 190 * 100 <= 20_000


def test_unknown_symbols_do_not_share_one_artificial_theme_cap():
    from utils.types import Position, ProductType
    rm = RiskManager(make_cfg(max_risk_per_trade_pct=1.0, max_exposure_per_theme_pct=10.0))
    held = Position(symbol="UNKNOWN_A", side=Side.BUY, quantity=90, entry_price=100,
                    stop_loss=99, target=103, strategy="x", product=ProductType.MIS,
                    entry_time=datetime.now())
    signal = Signal(symbol="UNKNOWN_B", side=Side.BUY, strategy="unit", entry_price=100,
                    stop_loss=99, target=103, timestamp=datetime(2024, 1, 2, 10, 0))
    d = rm.evaluate(signal, [held], 10_000_000)
    assert d.approved


def test_mapped_theme_cap_shrinks_quantity_to_remaining_room():
    from utils.types import Position, ProductType
    rm = RiskManager(make_cfg(max_risk_per_trade_pct=1.0, max_exposure_per_theme_pct=20.0))
    held = Position(symbol="HDFCBANK", side=Side.BUY, quantity=190, entry_price=100,
                    stop_loss=99, target=103, strategy="x", product=ProductType.MIS,
                    entry_time=datetime.now())
    signal = Signal(symbol="ICICIBANK", side=Side.BUY, strategy="unit", entry_price=100,
                    stop_loss=99, target=103, timestamp=datetime(2024, 1, 2, 10, 0))
    d = rm.evaluate(signal, [held], 10_000_000)
    assert d.approved and d.quantity == 10
    assert d.quantity * 100 + 190 * 100 <= 20_000


@pytest.mark.parametrize("stop,target", [(101.0, 103.0), (100.0, 103.0), (99.0, 100.0)])
def test_rejects_inverted_or_zero_width_buy_geometry(stop, target):
    rm = RiskManager(make_cfg())
    decision = rm.evaluate(make_signal(entry=100.0, stop=stop, target=target), [], 10_000_000)
    assert not decision.approved
    assert "invalid BUY geometry" in decision.reason
