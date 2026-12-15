# Live-Trading Pre-Flight Checklist

Do **not** skip steps. Progress: `backtest` → `paper` (multiple days) → tiny live
capital → scale slowly.

## Before the first live day
- [ ] Backtested on **real** historical data (not just synthetic) across bull,
      bear, and sideways periods.
- [ ] Ran **walk-forward** validation; results are stable across folds, not
      driven by one lucky window.
- [ ] Costs modelled: brokerage + STT + exchange + GST + slippage are included
      and the edge survives them.
- [ ] Paper-traded live-market days and reconciled fills/logs vs. expectation.
- [ ] Read and understood every gate in `risk/risk_manager.py`.

## Account & API
- [ ] Upstox API subscription active; app key/secret correct in `.env`.
- [ ] Upstox OAuth connected from dashboard; token is valid (expires 3:30 AM IST the following day).
- [ ] Sufficient margin/funds in the account for the configured `capital`.
- [ ] Static-IP VM (or reliable machine), clock synced, supervised process.

## Configuration sanity
- [ ] `mode: live` in config **and** `ALLOW_LIVE=true` in Bot-Hosting environment.
- [ ] `capital` matches what you actually intend to risk.
- [ ] `risk.max_risk_per_trade_pct` conservative (start ≤ 0.5%).
- [ ] `risk.max_daily_loss_pct` and `max_drawdown_pct` set to amounts you can
      stomach; kill switch tested in paper.
- [ ] `max_open_positions` and theme-exposure caps set.
- [ ] `execution.product` correct (MIS auto-squares off intraday).
- [ ] `entry_order_type: LIMIT`, `use_slm_for_stops: true`.
- [ ] `universe` contains only liquid instruments you understand.
- [ ] `session.no_new_trades_after` and `square_off_time` set inside market hours.
- [ ] `nse_holidays.txt` updated; today is a trading day.

## Safety systems verified (in paper)
- [ ] Protective stop is placed immediately after every entry.
- [ ] If a stop can't be placed, the position auto-flattens.
- [ ] Daily-loss, drawdown, consecutive-loss, and API-health kill switches fire.
- [ ] Square-off flattens everything before close.
- [ ] Skipped setups are logged with reasons (`rejections_*.jsonl`).

## During the session
- [ ] Alerts arriving (Telegram/email) for opens/closes/kill switches.
- [ ] Watching `logs/` heartbeat (equity, open risk).
- [ ] Ready to **manually flatten in the Upstox console** if anything looks wrong.

## Kill / abort
- [ ] Know how to stop the process (`Ctrl-C` / `systemctl stop`) — it attempts a
      clean square-off on shutdown.
- [ ] Know how to flatten positions manually from Upstox if the bot is unreachable.

## After the session
- [ ] Reconcile bot trades vs. Upstox tradebook.
- [ ] Review `trades_*.csv`, `risk_events_*.jsonl`, equity curve.
- [ ] Note deviations; adjust config, not emotions.
