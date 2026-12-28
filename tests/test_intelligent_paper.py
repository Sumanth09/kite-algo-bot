from engine.intelligent_paper import cost_adjusted_metrics, downtrend_relative_strength_qualified, five_minute_atr, upstox_intraday_charges


def test_minimum_net_profit_filter_rejects_tiny_positions():
    from engine.intelligent_paper import MIN_EXPECTED_NET_PROFIT
    tiny = cost_adjusted_metrics(100.0, 99.0, 102.5, quantity=1)
    viable = cost_adjusted_metrics(100.0, 99.0, 102.5, quantity=1000)
    assert tiny["expected_net_profit"] < MIN_EXPECTED_NET_PROFIT
    assert viable["expected_net_profit"] >= MIN_EXPECTED_NET_PROFIT


def test_cost_guard_flags_sbilife_like_tight_stop_setup():
    entry = 1806.90
    stop = 1803.40
    sizing_risk = max(entry - stop, entry * 0.005)
    target = entry + 2.5 * sizing_risk
    metrics = cost_adjusted_metrics(entry, stop, target, quantity=66)

    assert metrics["cost_to_risk"] > 0.25
    assert metrics["net_reward_r"] > 1.5


def test_cost_adjusted_reward_r_passes_reasonable_setup():
    metrics = cost_adjusted_metrics(100.0, 98.0, 105.0, quantity=1000)

    assert metrics["cost_to_risk"] < 0.25
    assert metrics["net_reward_r"] >= 1.5


def test_downtrend_allows_only_strong_relative_strength_breakout():
    assert downtrend_relative_strength_qualified(
        stock_return_pct=3.5, index_return_pct=-1.0, price=110.0,
        ema20=108.0, ema50=105.0, relative_volume=1.6, prior_high=109.0,
    )


def test_downtrend_rejects_weak_or_missing_relative_strength():
    base = dict(stock_return_pct=1.0, index_return_pct=-0.5, price=110.0,
                ema20=108.0, ema50=105.0, relative_volume=1.6, prior_high=109.0)
    assert not downtrend_relative_strength_qualified(**base)  # <2pp outperformance
    base["stock_return_pct"] = 3.0
    base["relative_volume"] = 1.1
    assert not downtrend_relative_strength_qualified(**base)
    base["relative_volume"] = 1.6
    base["index_return_pct"] = None
    assert not downtrend_relative_strength_qualified(**base)


def test_cost_ratio_uses_actual_stop_not_sizing_floor():
    # A 0.3% stop must not be treated as a 0.5% stop for cost-risk checks.
    entry = 100.0
    metrics = cost_adjusted_metrics(entry, 99.70, 100.75, quantity=100)
    assert metrics["cost_to_risk"] > 0.25
    assert metrics["net_reward_r"] < 1.5


def test_five_minute_atr_aggregates_one_minute_bars():
    import pandas as pd
    idx = pd.date_range("2026-12-17 09:15", periods=100, freq="min")
    frame = pd.DataFrame({"high":101.0, "low":100.0, "close":100.5}, index=idx)
    assert five_minute_atr(frame) == 1.0


def test_five_minute_atr_requires_fourteen_aggregated_bars():
    import pandas as pd
    idx = pd.date_range("2026-12-17 09:15", periods=60, freq="min")
    frame = pd.DataFrame({"high":101.0, "low":100.0, "close":100.5}, index=idx)
    assert five_minute_atr(frame) is None


def test_upstox_intraday_charges_respect_per_order_brokerage_cap():
    small = cost_adjusted_metrics(100.0, 99.0, 102.5, quantity=100)
    large = cost_adjusted_metrics(100.0, 99.0, 102.5, quantity=1000)
    assert small["total_charges"] > 0
    assert large["total_charges"] < 10 * small["total_charges"]
    assert large["cost_per_share"] < small["cost_per_share"]


def test_realized_charge_estimator_uses_actual_sell_price():
    fees = upstox_intraday_charges(100.0, 101.0, 500)
    assert fees > 0
    assert fees < 200


def test_downtrend_5m_guard_requires_completed_bullish_breakout():
    import pandas as pd
    from engine.intelligent_paper import downtrend_5m_confirmation
    idx = pd.date_range("2026-12-17 09:15", periods=306, freq="min")
    rows=[]
    for b in range(61):
        c=100+b*0.2
        if b==60: c=115.0
        bucket_volume = 2000.0 if b == 60 else 1000.0
        for _ in range(5): rows.append((c-0.1,c+0.1,c-0.2,c,bucket_volume))
    # Add one minute from the next bucket to model a still-forming 5-minute bar.
    rows.append((111.9,112.1,111.8,112.0,1000.0))
    frame=pd.DataFrame(rows,index=idx,columns=["open","high","low","close","volume"])
    assert downtrend_5m_confirmation(frame)
    flat=frame.copy(); flat[["open","high","low","close"]]=[100,101,99,100]
    assert not downtrend_5m_confirmation(flat)


def test_downtrend_5m_guard_excludes_incomplete_latest_bucket():
    import pandas as pd
    from engine.intelligent_paper import downtrend_5m_confirmation
    idx = pd.date_range("2026-12-17 09:15", periods=304, freq="min")
    close = [100 + (i // 5) * 0.2 for i in range(304)]
    frame = pd.DataFrame({
        "open": [v - 0.1 for v in close],
        "high": [v + 0.1 for v in close],
        "low": [v - 0.2 for v in close],
        "close": close,
        "volume": [1000.0] * 304,
    }, index=idx)
    # The final candle is at :18, so the latest five-minute bucket is incomplete.
    assert not downtrend_5m_confirmation(frame)


def test_sector_position_limit_blocks_third_mapped_sector_position():
    from engine.intelligent_paper import sector_position_limit_reached
    positions = {"HDFCBANK": {}, "ICICIBANK": {}}
    assert sector_position_limit_reached("SBIN", positions, max_per_sector=2)
    assert not sector_position_limit_reached("INFY", positions, max_per_sector=2)
    assert not sector_position_limit_reached("UNMAPPED", positions, max_per_sector=2)


def test_market_regime_requires_trend_slope_confirmation():
    import pandas as pd
    from engine.intelligent_paper import IntelligentPaperEngine

    class MarketData:
        def __init__(self, frame):
            self.frame = frame
        def get_frame(self, symbol):
            return self.frame

    rising = pd.Series([100 + i * 0.2 for i in range(100)])
    falling = pd.Series([120 - i * 0.2 for i in range(100)])
    def frame(close):
        return pd.DataFrame({"close": close, "high": close + 0.5, "low": close - 0.5})

    engine = IntelligentPaperEngine()
    assert engine._market_regime(MarketData(frame(rising)), "NIFTY 50")[0] == "uptrend"
    assert engine._market_regime(MarketData(frame(falling)), "NIFTY 50")[0] == "downtrend"


def test_high_volatility_guard_requires_completed_bullish_5m_confirmation():
    import pandas as pd
    from engine.intelligent_paper import high_volatility_5m_confirmation
    idx = pd.date_range("2026-12-21 09:15", periods=105, freq="min")
    rows = []
    for bucket in range(21):
        close = 100.0 + bucket * 0.2
        volume = 2000.0 if bucket == 20 else 1000.0
        for _ in range(5):
            rows.append((close - 0.1, close + 0.1, close - 0.2, close, volume))
    frame = pd.DataFrame(rows, index=idx, columns=["open", "high", "low", "close", "volume"])
    assert high_volatility_5m_confirmation(frame)
    incomplete = frame.iloc[:-1]
    assert not high_volatility_5m_confirmation(incomplete)


def test_high_volatility_risk_controls_are_stricter_than_normal_regime():
    from engine.intelligent_paper import (
        HIGH_VOLATILITY_RISK_MULTIPLIER,
        HIGH_VOLATILITY_SCORE_BUFFER,
    )
    assert HIGH_VOLATILITY_SCORE_BUFFER >= 5.0
    assert HIGH_VOLATILITY_RISK_MULTIPLIER <= 0.5


def test_intelligent_stop_uses_stop_price_not_worse_bar_close():
    from engine.intelligent_paper import intrabar_exit_reference
    result = intrabar_exit_reference({"stop": 95.0, "target": 110.0},
                                     {"open": 100.0, "high": 101.0, "low": 94.0, "close": 94.5})
    assert result == ("stop", 95.0)


def test_intelligent_gap_through_stop_fills_at_open_and_stop_wins_ambiguous_bar():
    from engine.intelligent_paper import intrabar_exit_reference
    gap = intrabar_exit_reference({"stop": 95.0, "target": 110.0},
                                  {"open": 93.0, "high": 112.0, "low": 92.0, "close": 108.0})
    assert gap == ("stop", 93.0)


def test_intelligent_target_uses_target_reference_price():
    from engine.intelligent_paper import intrabar_exit_reference
    result = intrabar_exit_reference({"stop": 95.0, "target": 110.0},
                                     {"open": 100.0, "high": 112.0, "low": 99.0, "close": 111.0})
    assert result == ("target", 110.0)


def test_intelligent_engine_does_not_open_before_0920():
    from datetime import time
    from engine.intelligent_paper import ENTRY_START
    assert ENTRY_START == time(9, 20)


def test_intelligent_daily_loss_guard_uses_net_pnl_and_date():
    from datetime import date
    from engine.intelligent_paper import daily_realized_net_pnl, daily_loss_limit_reached
    trades = [
        {"closed_at": "2026-12-21T09:15:00", "net_pnl": -2100.0},
        {"closed_at": "2026-12-21T10:00:00", "net_pnl": -950.0},
        {"closed_at": "2026-12-18T10:00:00", "net_pnl": -500.0},
    ]
    assert daily_realized_net_pnl(trades, date(2026, 12, 21)) == -3050.0
    assert daily_loss_limit_reached(trades, date(2026, 12, 21), 200000.0)
    assert not daily_loss_limit_reached(trades, date(2026, 12, 18), 200000.0)


def test_intelligent_daily_loss_guard_stays_inactive_above_limit():
    from datetime import date
    from engine.intelligent_paper import daily_loss_limit_reached
    trades = [{"closed_at": "2026-12-21T10:00:00", "net_pnl": -2999.99}]
    assert not daily_loss_limit_reached(trades, date(2026, 12, 21), 200000.0)


def test_execution_stress_adds_adverse_slippage_on_both_fills_without_mutating_trades():
    from engine.intelligent_paper import execution_stress_summary
    trades = [{
        "symbol": "TEST", "qty": 10, "entry": 100.0, "exit": 102.0,
        "net_pnl": 20.0, "regime": "uptrend", "strategy": "breakout",
    }]
    result = execution_stress_summary(trades, extra_slippage_bps=3.0)
    assert result["base_net_pnl"] == 20.0
    assert result["additional_slippage_drag"] == 0.61
    assert result["stressed_net_pnl"] == 19.39
    assert result["profitable_trades_after_stress"] == 1
    assert trades[0]["net_pnl"] == 20.0


def test_execution_stress_can_turn_small_winner_into_loss():
    from engine.intelligent_paper import execution_stress_summary
    trades = [{
        "qty": 100, "entry": 100.0, "exit": 100.1,
        "net_pnl": 1.0, "regime": "range", "strategy": "reversion",
    }]
    result = execution_stress_summary(trades, extra_slippage_bps=3.0)
    assert result["stressed_net_pnl"] < 0
    assert result["profitable_trades_after_stress"] == 0
    assert result["losing_trades_after_stress"] == 1


def test_intelligence_entry_cutoff_leaves_time_before_squareoff():
    from datetime import time
    from engine.intelligent_paper import ENTRY_CUTOFF, SQUARE_OFF_TIME
    assert ENTRY_CUTOFF == time(13, 30)
    assert ENTRY_CUTOFF < SQUARE_OFF_TIME


def test_intelligent_and_shared_upstox_fee_models_match():
    from analytics.charges import ChargesModel
    expected = ChargesModel().round_trip(100.0, 101.0, 500)
    actual = upstox_intraday_charges(100.0, 101.0, 500)
    assert abs(actual - expected) <= 0.01


def test_intelligence_never_bridges_score_threshold_with_gemini_review_band():
    from engine.intelligent_paper import passes_deterministic_score_gate

    assert not passes_deterministic_score_gate(63.6, 65.0)
    assert not passes_deterministic_score_gate(64.99, 65.0)
    assert passes_deterministic_score_gate(65.0, 65.0)
    assert passes_deterministic_score_gate(68.9, 65.0)
    assert not passes_deterministic_score_gate(None, 65.0)
