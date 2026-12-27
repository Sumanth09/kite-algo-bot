from datetime import datetime
from types import SimpleNamespace

from analytics.charges import ChargeConfig, ChargesModel
from engine.pipeline import TradingPipeline
from utils.types import ExitReason, Position, ProductType, Side


def test_upstox_intraday_charge_defaults_match_current_published_schedule():
    cfg = ChargeConfig()
    assert cfg.intraday_brokerage_pct == 0.1
    assert cfg.brokerage_cap == 20.0
    assert cfg.exch_txn_pct == 0.00307


def test_upstox_round_trip_charges_use_both_order_brokerage_caps():
    charges = ChargesModel().round_trip(
        entry_price=100.0,
        exit_price=101.0,
        qty=100,
        product=ProductType.MIS,
    )
    assert charges == 27.29


def test_closed_paper_trade_keeps_original_entry_score():
    recorded = []
    pipeline = TradingPipeline.__new__(TradingPipeline)
    pipeline.charges = ChargesModel()
    pipeline.trades = []
    pipeline.journal = SimpleNamespace(
        record_trade=lambda trade: recorded.append(trade),
        record_order=lambda event: None,
    )
    pipeline.risk = SimpleNamespace(record_trade_result=lambda pnl: None)
    pipeline.positions = SimpleNamespace(remove=lambda symbol: None)
    pipeline.notifier = None

    position = Position(
        symbol="TEST",
        side=Side.BUY,
        quantity=10,
        entry_price=100.0,
        stop_loss=99.0,
        target=102.0,
        strategy="test",
        product=ProductType.MIS,
        entry_time=datetime(2026, 12, 27, 10, 0),
        score=73.5,
        is_open=False,
        exit_price=101.0,
        exit_time=datetime(2026, 12, 27, 11, 0),
        exit_reason=ExitReason.SQUARE_OFF,
    )

    pipeline._book(position)

    assert len(recorded) == 1
    assert recorded[0].score == 73.5
