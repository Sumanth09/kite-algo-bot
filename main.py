"""Upstox Algo Bot — command-line entry point.

Usage:
    python main.py backtest [--config config/config.yaml] [--synthetic] [--walkforward]
    python main.py paper     [--config config/config.yaml]
    python main.py live       --config config/config.yaml     # needs ALLOW_LIVE=true
    python main.py auth                                        # generate daily token

Live mode is intentionally guarded: it runs only if config mode=live AND
ALLOW_LIVE=true AND Upstox credentials are present (see config/settings.py).
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta

from config.settings import load_config
from utils.logger import configure_logging, get_logger
from utils.types import Mode

logger = get_logger("main")


def _cmd_backtest(args) -> int:
    from backtest.backtester import Backtester
    from data.historical import CsvHistorical, load_universe
    from data.synthetic import (generate_drivers, generate_drivers_daily,
                                generate_universe, generate_universe_daily)
    from intelligence.events.synthetic import generate_events

    overrides = {"mode": "backtest"}
    if args.style:
        overrides["style"] = args.style
    cfg = load_config(args.config, cli_overrides=overrides)
    symbols = cfg.universe + cfg.index_symbols

    driver_data = None
    events = None
    if args.synthetic:
        logger.info("Generating synthetic %s data for %d symbols.", cfg.style, len(symbols))
        if cfg.style == "swing":
            # Swing needs many daily bars for indicator warm-up.
            days = max(args.days, 200)
            start = datetime.now() - timedelta(days=int(days * 1.6) + 40)
            data = generate_universe_daily(symbols, start, days=days)
            driver_data = generate_drivers_daily(start, days=days)
            events = generate_events(cfg.universe, start, days=days)
        else:
            start = datetime.now() - timedelta(days=40)
            data = generate_universe(symbols, start, days=args.days)
            driver_data = generate_drivers(start, days=args.days)
            events = generate_events(cfg.universe, start, days=args.days)
    else:
        loader = CsvHistorical(args.data_dir)
        start = datetime.fromisoformat(args.start) if args.start else datetime(2024, 1, 1)
        end = datetime.fromisoformat(args.end) if args.end else datetime.now()
        data = load_universe(loader, symbols, start, end)
        if not data:
            logger.error("No CSV data found in %s. Try --synthetic.", args.data_dir)
            return 1
        # Optional driver CSVs (same folder) for real-data backtests.
        driver_data = load_universe(loader, cfg.intermarket.drivers, start, end) or None

    index_data = {s: data.pop(s) for s in list(cfg.index_symbols) if s in data}
    bt = Backtester(cfg)
    if args.walkforward:
        bt.walk_forward(data, index_data, folds=args.folds)
    else:
        bt.run(data, index_data, driver_data=driver_data, events=events)
    return 0


def _cmd_paper(args) -> int:
    from data.synthetic import (generate_drivers, generate_drivers_daily,
                                generate_universe, generate_universe_daily)
    from engine.orchestrator import LiveOrchestrator
    from intelligence.events.synthetic import generate_events
    from replay import ReplayFeeder  # local helper below

    overrides = {"mode": "paper"}
    if args.style:
        overrides["style"] = args.style
    cfg = load_config(args.config, cli_overrides=overrides)
    orch = LiveOrchestrator(cfg)

    # For an offline paper demo we replay synthetic ticks through the engine.
    if cfg.style == "swing":
        days = max(args.days, 200)
        start = datetime.now() - timedelta(days=int(days * 1.6) + 40)
        data = generate_universe_daily(cfg.universe + cfg.index_symbols, start, days=days)
        drivers = generate_drivers_daily(start, days=days)
        events = generate_events(cfg.universe, start, days=days)
    else:
        start = datetime.now() - timedelta(days=20)
        data = generate_universe(cfg.universe + cfg.index_symbols, start, days=args.days)
        drivers = generate_drivers(start, days=args.days)
        events = generate_events(cfg.universe, start, days=args.days)

    # Seed the first 60 bars; the replayer feeds the rest as ticks (no look-ahead).
    seed = {s: df.iloc[:60] for s, df in data.items()}
    index_seed = {s: data[s].iloc[:60] for s in cfg.index_symbols if s in data}
    driver_seed = {s: df.iloc[:60] for s, df in drivers.items()}
    orch.prepare(history=seed, index_history=index_seed,
                 driver_history=driver_seed, events=events)

    feeder = ReplayFeeder(orch.md, {**data, **drivers}, warmup=60)
    feeder.run()
    orch.shutdown()
    return 0


def _cmd_live(args) -> int:
    from engine.orchestrator import LiveOrchestrator

    cfg = load_config(args.config)
    if cfg.mode is not Mode.LIVE:
        logger.error("Live guard blocked live mode. Set mode=live in config AND "
                     "ALLOW_LIVE=true in .env, with valid Upstox credentials.")
        return 2

    orch = LiveOrchestrator(cfg)
    # prepare_live loads Upstox instrument keys, seeds historical candles,
    # and wires the intelligence layer to the live market feed.
    orch.prepare_live()
    orch.run()
    return 0


def _cmd_auth(args) -> int:
    logger.error("Use the web dashboard → Setup → Connect Upstox to complete OAuth securely.")
    return 2


def _cmd_web(args) -> int:
    """Launch the local web dashboard (setup -> backtest -> paper/live)."""
    try:
        import uvicorn
    except ImportError:
        logger.error("Web UI needs fastapi + uvicorn. Run: pip install fastapi uvicorn")
        return 1
    from web.service import BotService
    from web.app import create_app

    service = BotService(config_path=args.config)
    app = create_app(service)
    logger.info("Dashboard at http://%s:%d  (Ctrl-C to stop)", args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Upstox Algo Bot")
    sub = p.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default="config/config.yaml")
    # None -> use the style from config.yaml; otherwise override it.
    common.add_argument("--style", choices=["intraday", "swing"], default=None)

    bt = sub.add_parser("backtest", parents=[common])
    bt.add_argument("--synthetic", action="store_true")
    bt.add_argument("--data-dir", default="data/csv")
    bt.add_argument("--start"); bt.add_argument("--end")
    bt.add_argument("--days", type=int, default=15)
    bt.add_argument("--walkforward", action="store_true")
    bt.add_argument("--folds", type=int, default=4)
    bt.set_defaults(func=_cmd_backtest)

    pp = sub.add_parser("paper", parents=[common])
    pp.add_argument("--days", type=int, default=15)
    pp.set_defaults(func=_cmd_paper)

    lv = sub.add_parser("live", parents=[common])
    lv.set_defaults(func=_cmd_live)

    au = sub.add_parser("auth", parents=[common])
    au.set_defaults(func=_cmd_auth)

    web = sub.add_parser("web", parents=[common])
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8000)
    web.set_defaults(func=_cmd_web)
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    configure_logging()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
