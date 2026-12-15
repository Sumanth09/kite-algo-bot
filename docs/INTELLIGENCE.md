# Event & Intermarket Intelligence Layer

This layer sits *on top of* the existing technical pipeline. It does not replace
any risk control, broker safeguard, or the shared backtest/paper/live pipeline —
it adds two new inputs (company events, cross-market context) and folds them into
a single explainable decision. The bot still trades automatically; it just skips
more trades, for better-documented reasons.

## Where it plugs in

```
strategy signal ─▶ technical_score ─┐
                                     │
active events   ─▶ event_score ──────┤
                                     ├─▶ DecisionEngine ─▶ final_signal_score
driver markets  ─▶ intermarket_score ┤     (weighted blend            trade_allowed
                                     │      + hard safety gates)       rejection_reasons)
market context  ─▶ regime_score,     │                                     │
                   liquidity, risk ──┘                                      ▼
                                                            RiskManager sizing ─▶ order
```

Every strategy signal on every bar produces a `StrategyDecision` with:
`strategy_name, base_signal, technical_score, event_score, intermarket_score,
final_signal_score, trade_allowed, rejection_reasons` — written to
`logs/decisions_<run>.jsonl` (requirement 6: "log why the trade was allowed or
blocked").

## Final decision formula

```
final = w_tech·technical + w_event·event + w_xm·intermarket
      + w_liq·liquidity + w_regime·regime + w_risk·risk        (weights in config)
```
Each sub-score is 0–100 (50 = neutral for the context scores). On top of the
blend there are **hard gates** — any one blocks the trade:
- technical signal failed its own R:R / score check
- **event blackout veto** (high-severity event window) unless the strategy is event-driven
- **strongly contradictory intermarket** context (`intermarket_score ≤ threshold`)
- **event-risk level ≥ block level** (default `high`)
- `final_signal_score < min_final_score`

## 1. Event intelligence (`intelligence/events/`)

- **schema.py** — `MarketEvent` (event_id, source, company_name, symbol, sector,
  event_type, headline, event_time, effective_date, event_phase, severity_score,
  relevance_score, sentiment_bias, confidence, raw_payload) and the `EventType`
  taxonomy (results, earnings call, product launch, AGM, board meeting, analyst
  meet, conference, corporate action, exchange disclosure, macro, …).
- **connectors/** — `CsvEventConnector` (offline/backtest), `NSEAnnouncementConnector`
  (best-effort live corporate announcements), and the `EventConnector` base for
  adding earnings-calendar / vendor feeds. Failures degrade gracefully.
- **classifier.py** — phase (pre/live/post), severity/relevance defaults, and a
  transparent headline-sentiment lexicon.
- **store.py** — `EventStore` persists `event_history.jsonl` + `event_features.jsonl`
  for backtesting and audit; indexed window queries per symbol.
- **engine.py** — `EventIntelligence`: refresh connectors → enrich → store, and
  the query API (`get_active_events`, `upcoming`, `event_risk`, `market_event_risk`).
- **scoring.py** — `EventScorer`: blackout veto (configurable pre/post windows by
  event type), alignment boost, uncertainty penalty → `event_score`.

**Configured blackouts** (`config.yaml → events.pre_blackout_minutes`): e.g. no
new breakout/mean-reversion trade in the 24h before results, or 3h before an
earnings call. Event-driven strategies (default: `gap_and_go`) are exempt.

## 2. Intermarket intelligence (`intelligence/intermarket/`)

- **assets.py** — canonical drivers (Nifty, Bank Nifty, sector indices, USDINR,
  crude, gold, silver, natgas, India VIX, a global-equity proxy, a 10Y-yield
  proxy) and **signed** stock/sector→driver maps (e.g. oil marketers are −crude,
  IT/pharma are +USDINR as exporters, banks lean on Bank Nifty and −VIX).
- **connectors.py** — `FrameIntermarketSource` (in-memory frames for
  backtest/paper) and `UpstoxIntermarketSource` (live, via a driver→Upstox-symbol
  map). Missing drivers are skipped.
- **analyzer.py** — `IntermarketAnalyzer`: each driver's recent direction ×
  its signed weight → net confirmation in [−1,+1], side-adjusted → `intermarket_score`
  (0–100), with a `contradictory` flag for the hard veto, plus rolling
  correlations for context.

## 3. Market context engine (`intelligence/context.py`)

`MarketContextEngine.build(now, index_frames)` synthesises one `MarketContext`
per bar (cached), available to every strategy *before* any trade:
`market_regime, sentiment_regime, event_risk_level, cross_asset_bias,
commodity_trend, currency_trend, intraday_regime, sector_regimes`. It exposes
`regime_score(side, symbol)` used in the blend.

## 4. Per-strategy switches (`config.yaml → strategies.<name>.params`)

- `use_events: true|false` — event score feeds this strategy's final score
- `use_intermarket: true|false` — cross-market confirmation feeds the final score
- `event_driven: true|false` — strategy may trade around events (blackout-exempt)

Safety vetoes (blackout, strong contradiction, high event risk) always apply when
the modules are enabled; the switches only control the *confidence blend*, so no
strategy trades blind into a known event.

## Data & storage

- `data/events/events.csv` — sample/editable event calendar (CSV connector input)
- `data/events/event_history.jsonl` — ingested event history (audit/backtest)
- `data/events/event_features.jsonl` — event-derived features per decision
- `logs/decisions_<run>.jsonl` — full per-signal decision + score breakdown

## Running

```bash
# Backtest generates a synthetic event calendar + driver series automatically:
python main.py backtest --synthetic --days 15

# Paper (offline replay) drives the full event+intermarket funnel:
python main.py paper --days 15

# Live: set intermarket.upstox_symbol_map for driver data, add "nse" to
# events.sources for live disclosures, then:
python main.py live --config config/config.yaml
```

## Caveats

- Synthetic events/drivers are for wiring/tests only — plug a **licensed** event
  and market-data feed before trading real money; verify NSE endpoint terms.
- Driver→stock relationships are simplified priors; re-estimate for your universe.
- The layer makes the bot *more* conservative (more skips). That is intended.
