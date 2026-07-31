# Risk & Compliance Notes — Indian Retail Algo Trading

**This is general information, not legal or financial advice.** Rules evolve;
verify the current position with SEBI, NSE, and Zerodha before deploying.

## Regulatory context
- **SEBI algo framework (retail):** SEBI has issued a framework bringing
  retail/API-based algorithmic trading under formal oversight. Brokers must
  register/tag algos, and there are obligations around approval, audit trails,
  and control. Zerodha communicates the applicable process for Kite Connect API
  users — **follow their current guidance and any algo-registration/tagging
  requirement.** Do not distribute or sell this as a signal service.
- **Personal use vs. others' money:** running an automated strategy on **your
  own** account via your own API is different from managing other people's money,
  which triggers additional registrations (PMS/RIA/etc.). Do not trade others'
  funds without the proper license.
- **Order tagging:** keep the order `tag` populated (this bot tags orders by
  strategy) to support audit and broker algo-identification requirements.

## Market-conduct guardrails baked into the bot
- **No manipulative logic.** Rule-based directional entries only; no spoofing,
  layering, self-trades, or quote-stuffing. Order-rate is throttled well below
  limits.
- **No "guaranteed profit" claims or logic.** Every strategy is probabilistic
  and can lose; risk controls assume losses are normal.
- **Respect broker/exchange constraints:** per-second and per-day order caps,
  tick/lot-size rounding, product-type rules (MIS auto square-off), and session
  timing (pre-open, continuous session, expiry-day caution).
- **Full audit trail:** every order, rejection, skipped setup, risk event, and
  completed trade is journalled to disk with timestamps.

## Risk-management posture (always active)
- Position size derived from stop distance and a small % of capital
  (default 0.5–1%).
- Daily-loss limit, peak-to-trough drawdown kill switch, consecutive-loss
  breaker, API-health kill switch.
- Max open positions, per-theme/sector exposure cap, capital-deployment cap.
- No averaging down, no martingale, no pyramiding; one position per symbol.
- Time-based exits and mandatory intraday square-off for MIS.

## Operational risk
- **Token hygiene:** access tokens rotate daily; store secrets only in `.env`
  (git-ignored). Never commit or share them.
- **Connectivity:** WebSocket drops flip the API kill switch; run on a stable,
  static-IP host with a supervised process.
- **Reconciliation:** always reconcile the bot's view against the Kite console.
  Treat the broker's records as the source of truth.
- **Testing discipline:** validate on real data and paper before risking money;
  re-validate periodically since edges decay.

## Taxes (informational)
Intraday equity is typically **speculative business income**; delivery trades
are capital gains (STCG/LTCG). STT and other charges apply per the official
schedule (modelled in `analytics/charges.py`). Consult a qualified CA for your
situation.

## Your responsibilities
You are solely responsible for: complying with SEBI/NSE/Zerodha rules and any
algo-registration requirement, the correctness of your configuration, and every
order the bot places on your account. Use at your own risk.
