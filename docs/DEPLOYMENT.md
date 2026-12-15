# Upstox Deployment Guide

## 1. Create the Upstox Developer app
1. Create an app in the Upstox Developer Console and note its API key and API secret.
2. Register this exact redirect URI (replace only if the Bot-Hosting domain changes):
   `https://kfm0p76ce4.apps.bot-hosting.cloud/api/auth/callback`
3. Add these values to the Bot-Hosting deployment environment:
   - `UPSTOX_API_KEY`
   - `UPSTOX_API_SECRET`
   - `UPSTOX_REDIRECT_URI` (the exact URL above)
4. Restart the deployment, open the dashboard, and choose **Setup → Connect Upstox**.
   Complete login on Upstox. The callback exchanges the one-time authorization code
   and stores the access token on the server. Never paste API secrets or access tokens
   into chat, source control, or browser-visible fields.

## 2. Access-token lifecycle
The standard Upstox access token expires at **3:30 AM IST the following day**.
Reconnect from **Setup → Connect Upstox** after expiry. The app uses OAuth state
validation and the registered redirect URI must exactly match the app configuration.

## 3. Safe validation before live trading
- Keep `ALLOW_LIVE=false`.
- Use **Test Upstox connection** to validate the profile and sample LTPs.
- Start **Data feed = Live (Upstox)** with **Execution = Paper** first. This polls
  Upstox LTP quotes and feeds the existing candle aggregation and strategy engine;
  paper fills do not send orders.
- Confirm historical candles, instrument mappings, feed health, signals and paper
  trades before considering any live-order mode.

## 4. Configuration and risk controls
`config/config.yaml` retains the existing strategies, universe, sizing, risk limits,
session timings, event intelligence and intermarket settings. Review all settings
before any live deployment. `mode: live` and `ALLOW_LIVE=true` are both required;
missing credentials or either guard downgrades the app to paper.

The Upstox instrument master is downloaded from the official BOD JSON file and maps
symbols to unique `instrument_key` values. For additional intermarket drivers,
set `intermarket.upstox_symbol_map` to canonical-name → Upstox instrument-key
pairs, for example `INDIAVIX: "NSE_INDEX|India VIX"`. Do not use Kite exchange
tokens or tradingsymbols.

## 5. Hosting and monitoring
The dashboard must bind to `0.0.0.0` and the port supplied by the host. On Bot-Hosting,
use the configured deployment startup command and keep this Upstox deployment
separate from any other running strategy services.

Monitor `logs/`, the dashboard's session health, and Upstox's order/position views.
Reconcile positions and fills with the broker after each session. Never assume a
successful API response means an order was filled; the adapter polls the order status.
