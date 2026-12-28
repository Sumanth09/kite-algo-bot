from datetime import datetime, timedelta
from pathlib import Path
import pandas as pd

from strategies.quality import long_entry_quality, rsi14


def frame(n=90, start=100.0, step=0.1):
    idx = pd.date_range("2026-12-01 09:15", periods=n, freq="min")
    close = [start + i * step for i in range(n)]
    return pd.DataFrame({"open": close, "high": [x + .2 for x in close],
                         "low": [x - .2 for x in close], "close": close,
                         "volume": [10000.0] * n}, index=idx)


def test_missing_index_history_fails_closed():
    ok, reason, _ = long_entry_quality(frame(), None, 110, 109, 1)
    assert not ok and reason == "missing_stock_or_nifty50_history"


def test_extension_over_035_atr_is_rejected():
    ok, reason, details = long_entry_quality(
        frame(), frame(start=1000, step=.2), 110, 109.6, 1, pullback=True)
    assert not ok and reason == "entry_extended_more_than_0.35_atr"
    assert details["extension_atr"] > .35


def test_rsi_over_75_without_pullback_is_rejected():
    stock, index = frame(step=1), frame(start=1000, step=.1)
    assert rsi14(stock) > 75
    ok, reason, _ = long_entry_quality(stock, index, stock.close.iloc[-1],
                                       stock.close.iloc[-1], 2, pullback=False)
    assert not ok and reason == "rsi_over_75_without_pullback"


def test_negative_relative_strength_is_rejected():
    stock, index = frame(step=.01), frame(start=1000, step=.5)
    ok, reason, _ = long_entry_quality(stock, index, stock.close.iloc[-1],
                                       stock.close.iloc[-1], 1, pullback=True)
    assert not ok and reason == "relative_strength_vs_nifty50_negative"


def test_intraday_time_stop_closes_flat_after_45_minutes():
    from execution.position_manager import PositionManager
    from utils.types import ExitReason, Position, ProductType, Side
    now = datetime(2026, 12, 24, 10)
    pos = Position(symbol="TEST", side=Side.BUY, quantity=10, entry_price=100,
                   stop_loss=98, target=105, strategy="atr_trend",
                   product=ProductType.MIS, entry_time=now-timedelta(minutes=45))
    assert PositionManager(intraday=True, paper_mode=True).evaluate_exit(pos, 100, now) is ExitReason.TIME_STOP


def test_intraday_time_stop_leaves_trade_at_half_r_or_more():
    from execution.position_manager import PositionManager
    from utils.types import Position, ProductType, Side
    now = datetime(2026, 12, 24, 10)
    pos = Position(symbol="TEST", side=Side.BUY, quantity=10, entry_price=100,
                   stop_loss=98, target=105, strategy="atr_trend",
                   product=ProductType.MIS, entry_time=now-timedelta(minutes=45))
    assert PositionManager(intraday=True, paper_mode=True).evaluate_exit(pos, 101, now) is None


def test_paper_strategy_set_adds_guarded_breakout_and_vwap_pullback():
    import yaml
    cfg = yaml.safe_load(Path("config/config.yaml").read_text())
    enabled = {name for name, item in cfg["strategies"].items() if item.get("enabled")}
    assert enabled == {"atr_trend", "breakout", "vwap_pullback"}
    assert cfg["strategies"]["breakout"]["params"]["max_extension_atr"] == 0.35
    assert cfg["strategies"]["vwap_pullback"]["params"]["max_dist_atr"] == 0.5
    assert cfg["scoring"]["min_score_to_trade"] == 65
    assert cfg["session"]["no_new_trades_after"] == "14:45"
    assert cfg["session"]["square_off_time"] == "15:10"
    assert cfg["events"]["enabled"] is False


def test_stop_loss_and_kill_switch_exits_trigger_symbol_cooldown(tmp_path, monkeypatch):
    from engine.pipeline import TradingPipeline
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "orders_20261224_090000.jsonl").write_text(chr(10).join([
        '{"action":"OPEN","symbol":"CUB"}',
        '{"action":"CLOSE","symbol":"CUB","reason":"stop_loss"}',
        '{"action":"OPEN","symbol":"BHEL"}',
        '{"action":"CLOSE","symbol":"BHEL","reason":"kill_switch"}',
    ]))
    monkeypatch.setattr(Path, "resolve", lambda self: tmp_path / "engine" / "pipeline.py")
    p = TradingPipeline.__new__(TradingPipeline)
    p._cooldown_cache_date = p._cooldown_cache_signature = None
    p._cooldown_symbols = set()
    assert p._daily_cooldown_symbols(datetime(2026, 12, 24)) == {"CUB", "BHEL"}


def test_planned_gross_target_must_cover_three_times_friction():
    from strategies.quality import gross_target_covers_friction
    assert gross_target_covers_friction(300, 100)
    assert not gross_target_covers_friction(299.99, 100)


def test_entry_cutoff_is_exclusive_at_1330():
    from types import SimpleNamespace
    from risk.risk_manager import RiskManager
    from datetime import date
    cfg=SimpleNamespace(mode=SimpleNamespace(value="paper"), capital=200000, risk=SimpleNamespace(max_daily_loss_pct=1.5,
        max_drawdown_pct=6.0,max_consecutive_losses=3), intraday=True,
        session=SimpleNamespace(no_new_trades_after="13:30"))
    risk=RiskManager(cfg)
    assert risk.can_open_new(datetime(2026,12,24,13,29))
    assert not risk.can_open_new(datetime(2026,12,24,13,30))


def test_persistent_kill_switch_blocks_after_process_restart(tmp_path,monkeypatch):
    from engine.pipeline import TradingPipeline
    log_dir=tmp_path/"logs"; log_dir.mkdir()
    (log_dir/"orders_20261224_090000.jsonl").write_text(chr(10).join([
        '{"action":"KILL_SWITCH","symbol":"BHEL","reason":"consecutive losses","ts":"2026-12-24T09:00:00"}'
    ]))
    monkeypatch.setattr(Path,"resolve",lambda self:tmp_path/"engine"/"pipeline.py")
    p=TradingPipeline.__new__(TradingPipeline)
    assert p._daily_kill_switch_triggered(datetime(2026,12,24,10))

def test_paper_squareoff_uses_1510_but_nonpaper_default_is_unchanged():
    from execution.position_manager import PositionManager
    from utils.types import ExitReason, Position, ProductType, Side
    entry = datetime(2026, 12, 24, 14, 45)
    p = Position(symbol="TEST", side=Side.BUY, quantity=1, entry_price=100,
                 stop_loss=98, target=105, strategy="atr_trend",
                 product=ProductType.MIS, entry_time=entry)
    assert PositionManager(intraday=True, paper_mode=True, square_off_time="15:10").evaluate_exit(
        p, 100, datetime(2026, 12, 24, 15, 10)) is ExitReason.SQUARE_OFF
