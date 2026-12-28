from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from analytics.charges import ChargesModel
from risk.risk_manager import RiskDecision
from utils.types import ProductType, Side


def test_intraday_paper_rejects_setup_with_too_little_expected_net_profit():
    from engine.pipeline import TradingPipeline, MIN_EXPECTED_NET_PROFIT

    skips = []
    pipeline = TradingPipeline.__new__(TradingPipeline)
    pipeline.instruments = SimpleNamespace(lot_size=lambda symbol: 1)
    pipeline.risk = SimpleNamespace(evaluate=lambda *args, **kwargs: RiskDecision(True, quantity=1))
    pipeline.positions = SimpleNamespace(open_positions=lambda: [])
    pipeline.execution = SimpleNamespace(
        broker=SimpleNamespace(_slippage_pct=0.0003),
        open_position=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not place order")),
    )
    pipeline.cfg = SimpleNamespace(mode=SimpleNamespace(value="paper"), intraday=True, execution=SimpleNamespace(product=ProductType.MIS))
    pipeline.charges = ChargesModel()
    pipeline.strategy_diagnostics = {"unit": {"risk_rejections": 0}}
    pipeline.journal = SimpleNamespace(record_skip=lambda *args: skips.append(args))

    signal = SimpleNamespace(
        symbol="TEST", strategy="unit", side=Side.BUY, entry_price=100.0,
        stop_loss=99.5, target=100.5, timestamp=datetime(2026, 12, 23, 10, 0),
        score=70.0,
    )
    pipeline._try_open(signal, 10000.0, True)

    assert pipeline.strategy_diagnostics["unit"]["risk_rejections"] == 1
    assert len(skips) == 1
    assert "expected net profit" in skips[0][2]
    assert MIN_EXPECTED_NET_PROFIT == 150.0


def test_paper_ledger_uses_completed_trade_csv_for_quantity_and_pnl(tmp_path, monkeypatch):
    import web.service as service_module
    from web.service import BotService

    monkeypatch.setattr(service_module, "_LOG_DIR", tmp_path)
    trade_file = tmp_path / "trades_20261223_090359.csv"
    trade_file.write_text(
        "symbol,side,strategy,quantity,entry_price,exit_price,entry_time,exit_time,stop_loss,target,exit_reason,score,pnl,charges,net_pnl,return_pct\n"
        "MSUMI,BUY,vwap_pullback,3333,42.05,41.70,2026-12-23T09:22:15,2026-12-23T11:15:11,41.70,42.80,stop_loss,68,-1166.55,96.26,-1262.81,-0.90\n"
    )
    service = BotService.__new__(BotService)
    service._scheduler_tz = ZoneInfo("Asia/Kolkata")

    rows = service._daily_order_ledger(include_pre_reset=True, all_days=True)

    assert len(rows) == 1
    assert rows[0]["symbol"] == "MSUMI"
    assert rows[0]["qty"] == 3333
    assert rows[0]["gross_pnl"] == -1166.55
    assert rows[0]["charges_est"] == 96.26
    assert rows[0]["net_pnl"] == -1262.81


def test_daily_loss_guard_aggregates_net_pnl_across_sessions_after_reset(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone
    from pathlib import Path
    from engine.pipeline import TradingPipeline

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    reset_epoch = datetime(2026, 12, 23, 4, 28, tzinfo=timezone.utc).timestamp()
    (log_dir / "paper_reset_20261223.json").write_text(json.dumps({"reset_epoch": reset_epoch}))
    (log_dir / "orders_20261223_060000.jsonl").write_text(
        '{"ts":"2026-12-23T04:00:00","action":"CLOSE","pnl":-500}\n'
        '{"ts":"2026-12-23T05:00:00","action":"CLOSE","pnl":-1000}\n'
    )
    monkeypatch.setattr(Path, "resolve", lambda self: tmp_path / "engine" / "pipeline.py")
    pipeline = TradingPipeline.__new__(TradingPipeline)
    pipeline._daily_pnl_cache_date = None
    pipeline._daily_pnl_cache_signature = None
    pipeline._daily_pnl_cache_value = 0.0

    assert pipeline._daily_realized_net_pnl(datetime(2026, 12, 23, 10, 0)) == -1000.0


def test_trade_journal_writes_header_when_file_exists_but_is_empty(tmp_path, monkeypatch):
    import analytics.journal as journal_module
    from analytics.journal import TradeJournal

    monkeypatch.setattr(journal_module, "_LOG_DIR", tmp_path)
    (tmp_path / "trades_empty-run.csv").write_text("")
    journal = TradeJournal("empty-run")

    assert journal._trade_header_written is False
