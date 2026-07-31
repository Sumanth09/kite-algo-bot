# Strategy Catalog

All strategies are **rule-based and explainable** — no black boxes, no curve-fit
ML. Each emits a `Signal` (entry, stop, target, and a `features` dict) which the
scoring engine grades 0–100. A trade fires only if the score clears
`min_score_to_trade` **and** risk:reward ≥ `min_risk_reward` **and** every risk
gate passes. Position size is always derived from stop distance and account risk
— never a fixed lot count.

> None of these are "guaranteed profit" systems. They are probabilistic edges
> that require discipline, costs modelling, and risk control to be viable. Edges
> decay; validate on your own data and re-check periodically.

---

## Shared exit framework (applies to every strategy)

- **Stop-loss**: strategy-defined structural level, widened/anchored by ATR.
- **Target**: `entry ± risk × target_rr` (reward:risk multiple per strategy).
- **Trailing**: once price moves `trail_trigger_r` × initial-risk in favour, a
  stop trails `trail_give_back_r` × risk behind the extreme; it only tightens.
- **Time stop**: exit after `max_holding_bars` if neither stop nor target hit.
- **Session square-off**: MIS positions flattened at `session.square_off_time`.
- **Invalidation**: optional per-strategy structural break exits early.
- **Re-entry**: max one position per symbol at a time (no averaging/pyramiding);
  a fresh entry is allowed only after a clean exit and a new qualifying signal.

---

## 1. Opening Range Breakout (ORB) — `strategies/orb.py`
- **Why high-probability:** the first 15 min set the day's initial balance; a
  break of that range *on expanding volume* aligned with the index tends to
  continue as trapped counter-traders cover.
- **Regime:** trending / volatile open. **Instruments:** liquid large-caps.
  **Timeframe:** 1–5 min.
- **Entry:** price closes beyond opening-range high/low with RVOL ≥ `min_rvol`.
- **Stop:** opposite side of the range or ATR-based, whichever is safer.
- **Target:** `target_rr` × risk (default 2R). **Trail:** shared framework.
- **Avoid:** RVOL below threshold, midday, gap-into-resistance, expiry chop.
- **R:R:** ≥ 1.5. **Fails when:** false break / immediate reclaim of the range.

## 2. VWAP Pullback — `strategies/vwap_pullback.py`
- **Why:** institutions benchmark to VWAP; the first pullback to VWAP in a
  trending stock is a low-risk continuation entry where big buyers defend.
- **Regime:** intraday trend. **Instruments:** liquid large-caps. **TF:** 3–5 min.
- **Entry:** trend (price vs EMA) intact, price tags VWAP within `max_dist_atr`
  then reclaims in the trend direction.
- **Stop:** just beyond VWAP by `atr_stop_mult` × ATR. **Target:** `target_rr`.
- **Avoid:** price far from VWAP (chasing), choppy/rangebound tape.
- **Fails when:** VWAP breaks and holds against the position.

## 3. Nifty / Bank Nifty Trend-Following — `strategies/index_trend.py`
- **Why:** indices trend more cleanly than single names; EMA cross confirmed by
  rising **ADX** filters the chop that kills trend systems.
- **Regime:** trending index days. **Instruments:** NIFTY 50 / NIFTY BANK (or
  futures/ETF proxies). **TF:** 5–15 min.
- **Entry:** fast/slow EMA cross with ADX ≥ `adx_min`.
- **Stop:** `atr_stop_mult` × ATR. **Target:** `target_rr` (default 2R).
- **Avoid:** low-ADX range days, expiry whipsaw.
- **Fails when:** ADX stays low and the cross whipsaws.

## 4. Gap-and-Go Momentum — `strategies/gap_and_go.py`
- **Why:** a stock gapping on real volume that holds its opening range shows a
  genuine demand imbalance; momentum persists in the first hour.
- **Regime:** momentum open. **Instruments:** liquid movers. **TF:** 1–5 min.
- **Entry:** gap between `min_gap_pct`–`max_gap_pct`, RVOL ≥ `min_rvol`, price
  breaks the opening range in the gap direction.
- **Stop:** day-open or ATR-based. **Target:** `target_rr`.
- **Avoid:** oversized exhaustion gaps, low RVOL, gaps into resistance.
- **Fails when:** the gap fills (fade).

## 5. Large-cap Mean Reversion — `strategies/mean_reversion.py`
- **Why:** liquid large-caps mean-revert on short horizons; buying short-term
  oversold (**RSI-2 < 10**) *only when the longer trend (SMA-200) is up* stacks
  a statistical edge with the primary trend.
- **Regime:** pullback within a trend. **Instruments:** index heavyweights.
  **TF:** 5–15 min or daily.
- **Entry:** price above trend SMA and RSI-2 oversold (mirror for shorts).
- **Stop:** `atr_stop_mult` × ATR. **Target:** `target_rr` (default 1.5R).
- **Avoid:** counter-trend, news-driven crashes, illiquid names.
- **Fails when:** the pullback becomes a trend reversal.

## 6. ATR Trend Continuation — `strategies/atr_trend.py`
- **Why:** riding an established trend with an ATR trailing stop lets winners run
  while capping give-back; entering on a shallow EMA pullback captures
  continuation with a volatility-adaptive stop.
- **Regime:** sustained trend. **Instruments:** liquid stocks & indices.
  **TF:** 5–15 min.
- **Entry:** rising/falling EMA, price pulls back to EMA then closes back in
  trend direction.
- **Stop:** `atr_stop_mult` × ATR (default 2). **Target:** `target_rr` (2.5R).
- **Avoid:** rangebound/low-ATR tape, exhaustion after extended runs.
- **Fails when:** trend stalls into a range.

## 7. Breakout with Liquidity + Volume — `strategies/breakout.py`
- **Why:** a clean break of an N-bar high on above-average volume in a liquid
  instrument marks a real supply/demand shift; requiring both a volume surge and
  adequate turnover filters false breaks and slippage traps.
- **Regime:** range-to-trend transition. **Instruments:** liquid large-caps.
  **TF:** 5–15 min.
- **Entry:** price breaks the `lookback`-bar high/low, RVOL ≥ `min_rvol`,
  turnover-based liquidity check passes.
- **Stop:** ATR-anchored near the broken level. **Target:** `target_rr`.
- **Avoid:** thin names, low RVOL, breaks into the close.
- **Fails when:** the break has no follow-through (bull/bear trap).

---

## Signal-quality score (0–100)

Weighted blend of normalised features (weights in `config.yaml → scoring`):
trend alignment, volume confirmation, VWAP alignment, index confirmation,
breakout quality, candle quality, time-of-day, volatility regime,
spread/liquidity quality, and risk:reward. Per-feature contributions are logged
so every decision is fully explainable. Raise `min_score_to_trade` to trade less
but higher-conviction; lower it to trade more.
