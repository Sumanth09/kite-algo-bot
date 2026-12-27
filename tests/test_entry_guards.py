from __future__ import annotations

from types import SimpleNamespace

import pandas as pd

from engine.pipeline import TradingPipeline
from strategies.base import StrategyContext
from strategies.breakout import LiquidityBreakout
from utils.types import Side


def test_breakout_skips_extended_chase(monkeypatch):
    idx = pd.date_range("2026-12-18 09:15", periods=35, freq="1min")
    close = [99.5] * 35
    high = [100.0] * 35
    low = [99.0] * 35
    volume = [1000.0] * 35
    close[-1] = 100.5
    high[-1] = 100.6
    low[-1] = 99.8
    volume[-1] = 10000.0
    df = pd.DataFrame({"open": close, "high": high, "low": low,
                       "close": close, "volume": volume}, index=idx)
    monkeypatch.setattr("strategies.breakout.ind.atr",
                        lambda frame, period: pd.Series(1.0, index=frame.index))
    monkeypatch.setattr("strategies.breakout.ind.relative_volume",
                        lambda series, period: pd.Series(2.0, index=series.index))
    monkeypatch.setattr("strategies.breakout.liquidity_quality", lambda frame: 1.0)
    strategy = LiquidityBreakout(params={"lookback": 20, "min_rvol": 1.8,
                                         "max_extension_atr": 0.35})
    ctx = StrategyContext(symbol="BBOX", now=idx[-1].to_pydatetime(), df=df)
    assert strategy.generate_signal(ctx) is None


def test_momentum_entry_blocked_when_market_regime_opposes_long():
    class Breakout:
        name = "breakout"

        @staticmethod
        def _p(key, default):
            return default

    signal = SimpleNamespace(side=Side.BUY, symbol="BBOX", strategy="breakout", stop_loss=99.0, entry_price=100.0, target=102.0)
    ctx = SimpleNamespace(market_context=SimpleNamespace(
        regime_score=lambda side, symbol: 23.4
    ))
    pipeline = TradingPipeline.__new__(TradingPipeline)
    decision = pipeline._evaluate(Breakout(), signal, ctx)
    assert decision.trade_allowed is False
    assert "market regime alignment" in decision.rejection_reasons[0]


def test_cross_session_guard_keeps_older_unmatched_position(tmp_path, monkeypatch):
    from datetime import datetime
    from pathlib import Path

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "orders_20261218_090000.jsonl").write_text(
        '{"action":"OPEN","symbol":"BBOX"}\n'
    )
    (log_dir / "orders_20261218_100000.jsonl").write_text(
        '{"action":"OPEN","symbol":"BBOX"}\n'
        '{"action":"CLOSE","symbol":"BBOX"}\n'
    )
    monkeypatch.setattr(Path, "resolve", lambda self: tmp_path / "engine" / "pipeline.py")
    pipeline = TradingPipeline.__new__(TradingPipeline)
    pipeline._active_cache_date = None
    pipeline._active_cache_signature = None
    pipeline._active_symbols = set()

    assert pipeline._daily_active_symbols(datetime(2026, 12, 18)) == {"BBOX"}


def test_vwap_pullback_blocked_when_bearish_market_alignment_is_weak():
    class VWAP:
        name = "vwap_pullback"
        @staticmethod
        def _p(key, default): return default
    signal = SimpleNamespace(side=Side.BUY, symbol="AFFLE", strategy="vwap_pullback", stop_loss=99.0, entry_price=100.0, target=102.0)
    ctx = SimpleNamespace(market_context=SimpleNamespace(regime_score=lambda side, symbol: 23.4))
    pipeline = TradingPipeline.__new__(TradingPipeline)
    decision = pipeline._evaluate(VWAP(), signal, ctx)
    assert not decision.trade_allowed
    assert "market regime alignment" in decision.rejection_reasons[0]


def test_execution_engine_refuses_invalid_buy_geometry_before_broker_call():
    from datetime import datetime
    from execution.execution_engine import ExecutionEngine
    from utils.types import Signal
    called = []
    broker = SimpleNamespace(place_order=lambda order: called.append(order))
    engine = ExecutionEngine(broker, SimpleNamespace(), SimpleNamespace())
    signal = Signal(symbol="TEST", side=Side.BUY, strategy="unit", entry_price=100.0,
                    stop_loss=101.0, target=103.0, timestamp=datetime(2026, 12, 18, 10, 0))
    assert engine.open_position(signal, 1) is None
    assert called == []


def test_pipeline_rejects_invalid_buy_geometry_before_scoring():
    class Strategy:
        name = "breakout"
        @staticmethod
        def _p(key, default): return default
    signal = SimpleNamespace(side=Side.BUY, symbol="TEST", strategy="breakout",
                             stop_loss=101.0, entry_price=100.0, target=103.0)
    pipeline = TradingPipeline.__new__(TradingPipeline)
    decision = pipeline._evaluate(Strategy(), signal, SimpleNamespace(market_context=None))
    assert not decision.trade_allowed
    assert "invalid BUY geometry" in decision.rejection_reasons[0]
