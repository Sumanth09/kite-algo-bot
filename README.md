# Upstox Algo Bot

![Python](https://img.shields.io/badge/Python_3.9+-3776ab?logo=python&logoColor=white) ![Upstox Developer API](https://img.shields.io/badge/Upstox-Upstox_Connect-ff5722) ![License: MIT](https://img.shields.io/badge/License-MIT-green.svg) ![Backtest | Paper | Live](https://img.shields.io/badge/modes-backtest_·_paper_·_live-blue)

A production-grade, **rule-based** automated trading system for the Indian
equity market, built around the **Upstox Developer API** API. It monitors live
market data, detects high-probability setups, and — when *every* risk and
compliance gate passes — places entry, protective stop-loss, target, and exit
orders on its own. It supports **backtesting, paper trading, and live trading**
through a single shared decision pipeline, in two selectable styles —
**intraday** (minute bars, MIS, auto square-off) and **swing** (daily bars, CNC
delivery, multi-day holds) — and ships with a **local web dashboard** covering
setup → backtest → execution. UI guide: [`docs/WEBUI.md`](docs/WEBUI.md).

> ⚠️ **Trading is risky. This is software, not financial advice.** No strategy
> here is a "guaranteed profit" system. Past/backtested performance does not
> predict future returns. You are fully responsible for any live orders. Start
> in `backtest` → `paper`, understand every gate, and risk only capital you can
> afford to lose. See [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md).

---

## Why this design is safe by default

- **Live mode cannot start by accident.** It requires `mode: live` in the
  config **and** `ALLOW_LIVE=true` in `.env` **and** valid Upstox credentials.
  Miss any one and it silently downgrades to paper with a loud warning.
- **The same code runs in backtest, paper and live** (`engine/pipeline.py`), so
  what you validate is what trades.
- **An order is placed only when all gates pass** — signal-quality score,
  risk:reward, position sizing, margin, session timing, instrument allow-list,
  broker/API health — otherwise the setup is **skipped and the reason logged**.
- **Every position gets a protective stop immediately after entry.** If the
  stop can't be placed, the position is flattened.
- **Hard kill switches**: daily loss, drawdown, consecutive losses, API health.

## Architecture at a glance

```
                 ┌──────────────┐   ticks/bars   ┌────────────────────┐
Upstox market feed ─▶│ MarketData   │───────────────▶│  TradingPipeline    │
 / CSV / synth   │  Engine      │                │  (shared core)      │
                 └──────────────┘                │  1 strategies       │
                                                 │  2 signal scoring   │
   config.yaml ─▶ ConfigManager ─▶ everything    │  3 risk manager     │
   .env (secrets)                                │  4 execution engine │
                                                 └─────────┬──────────┘
   Backtester ─┐                                           │ orders
   Orchestrator├─▶ same pipeline ◀───────────── BrokerBase ┤
   (paper/live)┘                          (Upstox | Paper)   ▼
                                                     Journal / Reports / Alerts
```

| Layer | Module | Responsibility |
|-------|--------|----------------|
| Config | `config/settings.py` | Typed config, secrets from env, **live-guard** |
| Broker | `broker/upstox_client.py`, `broker/paper_broker.py` | Orders, throttling, retries, fills |
| Data | `data/market_data.py`, `data/historical.py`, `data/instruments.py` | Live quote polling→candles, history, tick/lot sizes |
| Strategies | `strategies/*.py` | 7 rule-based setups + shared feature builders |
| Scoring | `signals/scoring.py` | Weighted 0–100 technical conviction score |
| **Event intel** | `intelligence/events/` | Company/market event monitoring, blackout windows, `event_score` |
| **Intermarket** | `intelligence/intermarket/` | Cross-market (indices/FX/commodities/VIX/global) confirmation, `intermarket_score` |
| **Context** | `intelligence/context.py` | Synthesised market/sector/sentiment/event regime |
| **Decision** | `signals/decision.py` | Composite `final_signal_score` + hard safety gates |
| Risk | `risk/risk_manager.py` | Sizing + all pre-trade gates + kill switches |
| Execution | `execution/*.py` | Entry+stop placement, trailing, exits |
| Engine | `engine/pipeline.py`, `engine/orchestrator.py` | Decision core + session loop |
| Backtest | `backtest/backtester.py` | Event-driven replay, walk-forward |
| Analytics | `analytics/*.py` | Indicators, charges, journal, reports |
| Alerts | `alerts/notifier.py` | Telegram / email / console |

### Pre-trade decision funnel (every signal, every bar)

`technical_score` (strategy) → `event_score` (blackout/alignment) →
`intermarket_score` (cross-market confirmation) → `regime`/`liquidity`/`risk`
(market context) → **composite `final_signal_score` + hard gates** →
RiskManager sizing → order. Any gate fails ⇒ the setup is skipped and the reason
is written to `logs/decisions_<run>.jsonl`. Full details in
[`docs/INTELLIGENCE.md`](docs/INTELLIGENCE.md).

## Quick start

```bash
cd upstox-algo-bot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # fill in Upstox credentials later; not needed for backtest

# 0) Web dashboard — setup -> backtest -> paper/live, all in the browser
python main.py web            # then open http://127.0.0.1:8000

# 1) Backtest on synthetic data (no data or keys required)
python main.py backtest --synthetic --days 15

# Swing trading (daily bars, CNC delivery, multi-day holds):
python main.py backtest --synthetic --style swing --days 200
python main.py paper --style swing

# 2) Walk-forward validation
python main.py backtest --synthetic --walkforward --folds 4

# 3) Backtest on your own CSVs (data/csv/<SYMBOL>.csv with date,open,high,low,close,volume)
python main.py backtest --data-dir data/csv --start 2024-01-01 --end 2024-06-30

# 4) Paper trade (offline replay of the full live pipeline)
python main.py paper --days 15

# 5) Run tests
pytest -q
```

## Going live (short version — read the full guides first)

1. Register `https://YOUR-BOT-DOMAIN/api/auth/callback` as the Upstox app redirect URI; set `UPSTOX_API_KEY`, `UPSTOX_API_SECRET` and `UPSTOX_REDIRECT_URI` in the host environment.\n2. Open the dashboard → Setup → Connect Upstox. Complete OAuth; the server saves the access token.
3. Keep live disabled until paper validation; only then set `ALLOW_LIVE=true` in the host environment.
4. In `config/config.yaml`: set `mode: live`, review `risk:` and `universe:`.
5. `python main.py live --config config/config.yaml`

Full instructions: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) ·
Pre-flight: [`docs/LIVE_CHECKLIST.md`](docs/LIVE_CHECKLIST.md) ·
Strategy catalog: [`docs/STRATEGIES.md`](docs/STRATEGIES.md) ·
**Event & intermarket intelligence: [`docs/INTELLIGENCE.md`](docs/INTELLIGENCE.md)** ·
Compliance: [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md)

## Configuration

All behaviour is driven by `config/config.yaml` (committed, no secrets) and
`.env` (secrets only). Key blocks: `risk`, `execution`, `session`, `scoring`,
`strategies`, and the intelligence blocks `events`, `intermarket`, `decision`.
Change risk %, thresholds, product type (MIS/CNC/NRML), blackout windows, driver
mappings, decision weights, and toggle individual strategies (plus their
`use_events` / `use_intermarket` switches) without touching code.

## Reports & logs (written to `logs/` and `data/events/`)

`trades_<run>.csv`, `orders_<run>.jsonl`, `rejections_<run>.jsonl` (incl. every
skipped setup + reason), `decisions_<run>.jsonl` (every signal's six sub-scores +
allow/block reasons), `risk_events_<run>.jsonl`, `equity_<run>.csv`,
`data/events/event_history.jsonl`, `data/events/event_features.jsonl`, plus the
printed performance report (win rate, profit factor, expectancy, max drawdown,
per-strategy breakdown).

## Project layout

```
config/  broker/  data/  strategies/  signals/  risk/  execution/
intelligence/{events,intermarket}/  engine/  backtest/  analytics/
alerts/  utils/  tests/  logs/  docs/
main.py  replay.py  requirements.txt  .env.example
```

## License / disclaimer

Provided as-is for educational and personal-automation use. Not investment
advice. Verify NSE holidays, lot sizes, charges, and Upstox API terms before
trading real money.


---

## Author

Built by [Koustubh Sharma](https://koustubhsharma.com) — risk & business-intelligence
analyst in fintech lending, applying professional credit-risk controls
(kill switches, position sizing, gate-based order admission) to personal
algorithmic trading. Peer-reviewed author on AI-driven financial risk
(IEEE, ACM, Springer).

If the safety-gate architecture is useful to your own bot, a ⭐ helps others find it.
