# Upstox Deployment Guide

## 1. Upstox API app setup
1. Subscribe to **Upstox API** (₹ monthly) at https://upstox.trade and create an
   app. Note the **API key** and **API secret**.
2. Set the app's **redirect URL** to something you control (e.g.
   `https://127.0.0.1/` for manual copy of the `request_token`).
3. Put `UPSTOX_API_KEY` and `UPSTOX_API_SECRET` in `.env`.

## 2. Daily access-token generation
Upstox access tokens **expire every morning (~7:30 AM IST)** and must be
regenerated each trading day:
```bash
python main.py auth
# open the printed login URL, log in, copy request_token from the redirect,
# paste it back; copy the resulting UPSTOX_ACCESS_TOKEN into .env
```
Automate this with a scheduled job that runs before market open, or use a small
Flask postback handler on the redirect URL to capture `request_token`
automatically. **Never commit the token.**

## 3. Static IP (recommended for live)
Upstox is more reliable and some setups require a stable IP. Deploy on a small
cloud VM (e.g. an India-region instance) with a **static/elastic IP**. Benefits:
- consistent WebSocket connectivity and lower latency to NSE,
- machine runs the session unattended,
- avoids home-network drops mid-session.

Keep the VM's clock synced (`chrony`/`ntp`) — session-timing gates depend on it.

## 4. Environment
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # includes Upstox API for live
```

## 5. Configuration for live
`config/config.yaml`:
- `mode: live`
- review `capital`, `universe` (liquid names only), `index_symbols`
- review the entire `risk:` block — **start conservative** (0.5% risk/trade,
  low `max_daily_loss_pct`, `max_open_positions: 2–3`)
- `execution.product`: `MIS` (intraday, auto square-off) is the default;
  `CNC` for delivery, `NRML` for carry-forward F&O
- keep `execution.entry_order_type: LIMIT` (bounded slippage) and
  `use_slm_for_stops: true`

`.env`:
- `ALLOW_LIVE=true` (the explicit arming switch)
- valid `UPSTOX_API_KEY`, `UPSTOX_API_SECRET`, `UPSTOX_ACCESS_TOKEN`
- optional `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` for alerts

## 5b. Live market data (indices, FX, commodities)

The bot separates the **data feed** from the **execution broker**, so you can run
**paper trading on the real Upstox live feed** (real ticks, simulated fills) before
risking any capital — the safest way to validate live behaviour. In the web
dashboard set *Data feed = Live (Upstox)* and *Execution = Paper*; from the CLI this
is what `prepare_live()` wires up.

Driver data:
- **Indices** (`NIFTY 50`, `NIFTY BANK`) resolve automatically from the NSE feed.
- **Currency / commodity / other** drivers live on other Upstox segments. Map them
  in `config.yaml → intermarket.upstox_symbol_map` as
  `CANONICAL: "EXCHANGE:TRADINGSYMBOL"` (CDS = currency, MCX = commodities,
  NFO = F&O). These are dated futures contracts — **update the contract month**
  as they roll. Unmapped drivers are skipped gracefully.
- Use the **Test Upstox connection** button (or check logs) to confirm the feed and
  LTPs before starting.

## 6. Instrument & holiday data
- Lot sizes / tick sizes are pulled from Upstox's instrument dump at startup for
  live; verify index lot sizes each expiry.
- Update `config/nse_holidays.txt` yearly from the official NSE circular.

## 7. Order throttling & reliability
The Upstox adapter enforces `max_orders_per_second` and `max_orders_per_day`,
retries transient API errors with exponential backoff, validates order fields
pre-submit, and surfaces rejections to the journal. Tune the caps to stay well
inside Upstox's published rate limits.

## 8. Running live
```bash
python main.py live --config config/config.yaml
```
The orchestrator seeds indicator history from Upstox, subscribes to the WebSocket,
runs the session loop with heartbeat kill-switch checks, and squares off at
`session.square_off_time`. Watch `logs/` and your alert channel.

## 9. Process supervision
Run under `systemd`, `supervisor`, or `tmux` so a crash restarts cleanly. On
restart before close, the bot re-seeds history; reconcile any positions with
Upstox's console. Recommended `systemd` unit sketch:
```ini
[Service]
WorkingDirectory=/opt/upstox-algo-bot
ExecStart=/opt/upstox-algo-bot/.venv/bin/python main.py live
Restart=on-failure
RestartSec=15
```

## 10. Monitoring
- Alerts on every open/close, kill switch, and session start/end.
- Tail `logs/risk_events_*.jsonl` and `logs/rejections_*.jsonl`.
- Reconcile the bot's positions against the Upstox web/mobile console daily.
