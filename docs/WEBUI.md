# Web Dashboard

A local, single-page control panel over the same engine — no build step, no
external services. It runs a thin FastAPI backend ([web/app.py](../web/app.py))
that delegates to [web/service.py](../web/service.py), which drives the existing
backtester and orchestrator.

## Launch

```bash
source .venv/bin/activate
python main.py web                 # http://127.0.0.1:8000
python main.py web --port 9000     # custom port
```

## Tabs

### 1. Setup
- **Style toggle** — Intraday (MIS, minute bars) vs Swing (CNC, daily bars).
- **Capital**, **universe** (comma-separated symbols).
- **Risk & thresholds** — max risk/trade %, max daily loss %, max open positions,
  min technical score, min final (composite) score.
- **Event intelligence** / **Intermarket** on/off.
- **Strategies** — enable/disable each; rows dim when they don't apply to the
  selected style.
- **Apply settings** = session-scoped overrides (config.yaml untouched).
  **Save to config.yaml** persists them.
- **Upstox login** — generate the Upstox OAuth login URL, paste the `request_token`
  from the redirect, exchange it; the daily access token is written to `.env`.

### 2. Backtest
Pick style + days (+ optional walk-forward), **Run**. Generates synthetic price
data, an event calendar, and intermarket driver series, runs the full pipeline,
and shows: metric cards (win %, net P&L, profit factor, expectancy, max DD),
an **equity curve**, a per-strategy table, and the full **trade blotter**.

### 3. Paper / Live
Two independent dimensions:

- **Data feed** — `Simulated` (offline synthetic replay) or `Live (Upstox)` (real
  websocket ticks + historical seed from Upstox).
- **Execution** — `Paper` (PaperBroker, no real orders) or `Live` (UpstoxBroker,
  real orders — guarded).

The useful combinations:

| Data feed | Execution | What it does |
|-----------|-----------|--------------|
| Simulated | Paper | Offline demo (no Upstox needed) |
| **Live (Upstox)** | **Paper** | **Real market data, simulated fills — watch the bot on the live market safely** |
| Live (Upstox) | Live | Real data + real orders (needs `mode=live` + `ALLOW_LIVE=true` + token) |
| Simulated | Live | Rejected (nonsensical) |

**Test Upstox connection** button verifies your session and prints a few live LTPs
before you start. When a live session runs, the panel shows **websocket
connected / down** plus streaming LTPs.

- **Style**, **days**, **speed** (sim only — seconds/bar of the paced replay).
- **Start / Stop**, a progress bar, and live-updating panels (polled ~1.5s):
  - equity / realized / unrealized / open-risk cards,
  - **open positions** (entry, price, stop, target, unrealized P&L),
  - **decisions feed** — every signal's ALLOW/BLOCK verdict, the six sub-scores
    (technical / event / intermarket / liquidity / regime / risk), and the
    block reason,
  - **closed trades** blotter,
  - a **kill-switch** banner if a global stop trips.

## How it maps to the engine

| UI action | Backend | Engine |
|-----------|---------|--------|
| Setup → Apply/Save | `update_config` / `save_config` | in-memory overrides on `AppConfig`, optional YAML write |
| Backtest → Run | `start_backtest` (thread) | `Backtester.run` |
| Session → Start (paper) | `start_session` (thread) | `LiveOrchestrator` + paced `ReplayFeeder` |
| Session → Start (live) | `_start_live` | `LiveOrchestrator.run` (guarded) |
| status/positions/decisions/trades | `status` / `decisions` / `trades` | reads pipeline state + `logs/decisions_<run>.jsonl` |
| Upstox OAuth login | `upstox_login_url` / `upstox_exchange_token` | Upstox API session, writes `.env` |

## Notes
- Config edits are **session-scoped** until you click *Save to config.yaml*
  (which rewrites the file without YAML comments).
- Paper mode replays synthetic data through the real live code path — great for
  demos and validation, but it is not real-market data.
- Live control from the browser still obeys every safety gate and the live-arm
  guard; treat it exactly like `python main.py live`.
- The dashboard binds to `127.0.0.1` (local only). Don't expose it to a network
  without adding authentication.
