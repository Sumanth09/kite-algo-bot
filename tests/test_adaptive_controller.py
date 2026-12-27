from intelligence.adaptive_controller import AdaptiveController

def test_adaptation_waits_for_minimum_sample(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    first = c.evaluate("uptrend", {"momentum_breakout": 60})
    assert first["scores"]["momentum_breakout"] == 60
    assert first["stats"]["momentum_breakout"]["ready"] is False

def test_adaptation_is_bounded_and_persisted(tmp_path):
    path = tmp_path / "learning.json"
    c = AdaptiveController(path)
    for _ in range(8):
        c.record("uptrend", "momentum_breakout", 100)
    result = c.evaluate("uptrend", {"momentum_breakout": 60})
    assert result["stats"]["momentum_breakout"]["ready"] is True
    assert result["scores"]["momentum_breakout"] <= 72
    restored = AdaptiveController(path)
    assert restored.status()["performance"]["uptrend"]["momentum_breakout"]["trades"] == 8

def test_high_volatility_uses_stricter_threshold(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    assert c.evaluate("high_volatility", {"x": 90})["threshold"] == 78


def test_repeated_regime_strategy_losses_raise_entry_bar(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    for pnl in (-100.0, -200.0, -300.0):
        c.record("downtrend", "relative_strength_leader", pnl)
    result = c.evaluate("downtrend", {"relative_strength_leader": 83.0}, symbol="AFFLE")
    assert result["loss_guard_active"] is True
    assert result["threshold"] == 77.0
    assert result["stats"]["relative_strength_leader"]["regime_loss_penalty"] <= -8.0
    assert result["scores"]["relative_strength_leader"] <= 75.0


def test_single_symbol_loss_reduces_only_that_symbols_score(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    c.seed_from_trades([{
        "symbol": "BSE", "strategy": "momentum_breakout", "regime": "high_volatility",
        "opened_at": "2026-12-21T09:15:00", "closed_at": "2026-12-21T09:56:00",
        "net_pnl": -616.63,
    }])
    bse = c.evaluate("high_volatility", {"momentum_breakout": 79.0}, symbol="BSE")
    other = c.evaluate("high_volatility", {"momentum_breakout": 79.0}, symbol="OTHER")
    assert bse["scores"]["momentum_breakout"] == 74.0
    assert other["scores"]["momentum_breakout"] == 79.0
    assert bse["stats"]["momentum_breakout"]["symbol_loss_penalty"] == -5.0


def test_historical_trade_seeding_is_idempotent(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    trade = {
        "symbol": "CUB", "strategy": "trend_continuation", "regime": "high_volatility",
        "opened_at": "2026-12-21T09:08:00", "closed_at": "2026-12-21T09:15:00",
        "net_pnl": -2619.71,
    }
    c.seed_from_trades([trade])
    c.seed_from_trades([trade])
    assert c.symbol_outcomes["CUB"] == [-2619.71]


def test_severe_single_symbol_loss_gets_stronger_symbol_penalty(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    c.seed_from_trades([{
        "symbol": "CUB", "strategy": "trend_continuation", "regime": "high_volatility",
        "opened_at": "2026-12-21T09:08:00", "closed_at": "2026-12-21T09:15:00",
        "net_pnl": -2619.71,
    }])
    result = c.evaluate("high_volatility", {"trend_continuation": 85.0}, symbol="CUB")
    assert result["stats"]["trend_continuation"]["symbol_loss_penalty"] == -8.0
    assert result["scores"]["trend_continuation"] == 77.0
    assert not result["symbol_vetoes"]


def test_repeated_losing_pattern_adjusts_confidence_but_never_hard_vetoes(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    for pnl in (-100.0, -200.0, 50.0):
        c.record("high_volatility", "momentum_breakout", pnl)
    result = c.evaluate("high_volatility", {"momentum_breakout": 95.0}, symbol="NEWSTOCK")
    assert result["stats"]["momentum_breakout"]["regime_loss_penalty"] < 0
    assert result["scores"]["momentum_breakout"] < 95.0
    assert not result["vetoes"]
    assert not result["symbol_vetoes"]


def test_pattern_veto_does_not_trigger_on_small_sample(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    for pnl in (-100.0, -200.0):
        c.record("high_volatility", "momentum_breakout", pnl)
    result = c.evaluate("high_volatility", {"momentum_breakout": 95.0})
    assert "momentum_breakout" not in result["vetoes"]


def test_pattern_veto_is_specific_to_regime_and_strategy(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    for pnl in (-100.0, -200.0, -300.0):
        c.record("high_volatility", "momentum_breakout", pnl)
    other_regime = c.evaluate("uptrend", {"momentum_breakout": 95.0})
    other_setup = c.evaluate("high_volatility", {"trend_pullback": 95.0})
    assert not other_regime["vetoes"]
    assert not other_setup["vetoes"]


def test_repeated_symbol_losses_reduce_confidence_without_blacklisting(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    c.seed_from_trades([
        {"symbol": "DEEPAKFERT", "opened_at": f"2026-12-{day}T09:30:00", "closed_at": f"2026-12-{day}T10:00:00", "strategy": "relative_strength_leader", "net_pnl": pnl}
        for day, pnl in ((18, -1000.0), (19, 200.0), (20, -300.0))
    ])
    result = c.evaluate("uptrend", {"momentum_breakout": 90.0}, symbol="DEEPAKFERT")
    assert result["stats"]["momentum_breakout"]["symbol_loss_penalty"] == -10.0
    assert result["scores"]["momentum_breakout"] == 80.0
    assert not result["symbol_vetoes"]


def test_one_symbol_loss_does_not_trigger_hard_veto(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    c.seed_from_trades([{
        "symbol": "CUB", "opened_at": "2026-12-21T09:08:00", "closed_at": "2026-12-21T09:15:00",
        "strategy": "trend_continuation", "net_pnl": -2619.71,
    }])
    result = c.evaluate("high_volatility", {"trend_continuation": 85.0}, symbol="CUB")
    assert not result["symbol_vetoes"]


def test_similar_historical_setup_reduces_score_without_veto(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    features = {
        "relative_volume": 1.6, "relative_strength_vs_index_pct": 3.2,
        "ema_gap_pct": 1.1, "rsi14": 61.0, "return_20_bars_pct": 4.0,
        "stop_distance_pct": 1.2, "breakout": True, "pullback": False,
        "trend_continuation": True,
    }
    for pnl in (-500.0, -300.0, 100.0):
        c.record("downtrend", "relative_strength_leader", pnl, features=features)
    result = c.evaluate("downtrend", {"relative_strength_leader": 90.0}, symbol="NEWSTOCK", features=features)
    stat = result["stats"]["relative_strength_leader"]
    assert stat["similar_setup_trades"] == 3
    assert stat["similar_setup_score_penalty"] == -8.0
    assert result["scores"]["relative_strength_leader"] < 90.0
    assert not result["vetoes"] and not result["symbol_vetoes"]


def test_different_setup_does_not_inherit_loss_penalty_from_feature_memory(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    losing = {
        "relative_volume": 1.1, "relative_strength_vs_index_pct": 0.2,
        "ema_gap_pct": 0.1, "rsi14": 45.0, "return_20_bars_pct": 0.3,
        "stop_distance_pct": 2.0, "breakout": False, "pullback": True,
        "trend_continuation": False,
    }
    stronger = {
        "relative_volume": 3.0, "relative_strength_vs_index_pct": 6.0,
        "ema_gap_pct": 2.5, "rsi14": 64.0, "return_20_bars_pct": 8.0,
        "stop_distance_pct": 0.7, "breakout": True, "pullback": False,
        "trend_continuation": True,
    }
    for pnl in (-500.0, -300.0, -100.0):
        c.record("downtrend", "relative_strength_leader", pnl, features=losing)
    result = c.evaluate("downtrend", {"relative_strength_leader": 90.0}, features=stronger)
    assert result["stats"]["relative_strength_leader"]["similar_setup_trades"] == 0
    assert result["stats"]["relative_strength_leader"]["similar_setup_score_penalty"] == 0.0


def test_three_repeated_regime_strategy_losses_veto_pattern_not_symbol(tmp_path):
    c = AdaptiveController(tmp_path / "learning.json")
    for pnl in (-100.0, -200.0, -300.0):
        c.record("uptrend", "momentum_breakout", pnl)
    result = c.evaluate("uptrend", {"momentum_breakout": 99.0}, symbol="ANY_STOCK")
    assert "momentum_breakout" in result["vetoes"]
    assert result["stats"]["momentum_breakout"]["pattern_veto"] is True
    assert result["vetoes"]["momentum_breakout"]["sample"] == 3
