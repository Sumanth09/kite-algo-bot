"""Intermarket driver definitions and stock/sector -> driver mappings.

Encodes *which* external markets matter for a given stock/sector and the
*expected sign* of the relationship. A positive weight means "driver up is
bullish for the stock"; negative means "driver up is bearish". These are the
economically-motivated links the analyzer uses to confirm or veto trades.

Weights are intentionally simple and configurable — override via config if you
have better estimates for your universe.
"""
from __future__ import annotations

from typing import Dict

# Canonical driver symbols. Map these to real tradables/tickers in the connector.
NIFTY = "NIFTY 50"
BANKNIFTY = "NIFTY BANK"
USDINR = "USDINR"
CRUDE = "CRUDEOIL"
GOLD = "GOLD"
SILVER = "SILVER"
NATGAS = "NATURALGAS"
VIX = "INDIAVIX"          # risk-on/off proxy (inverse)
GLOBAL = "GLOBAL_EQ"      # global equity proxy (e.g. S&P/Nasdaq/Dow future)
YIELD = "IN10Y"           # 10Y g-sec yield proxy (if available)

ALL_DRIVERS = [NIFTY, BANKNIFTY, USDINR, CRUDE, GOLD, SILVER, NATGAS, VIX, GLOBAL, YIELD]

# Coarse sector classification for the sample universe. Extend as needed.
SECTOR_MAP: Dict[str, str] = {
    "HDFCBANK": "banks", "ICICIBANK": "banks", "SBIN": "banks",
    "AXISBANK": "banks", "KOTAKBANK": "banks",
    "INFY": "it", "TCS": "it", "WIPRO": "it", "HCLTECH": "it", "TECHM": "it",
    "RELIANCE": "energy", "ONGC": "energy", "BPCL": "oil_mktg", "IOC": "oil_mktg",
    "BHARTIARTL": "telecom",
    "LT": "capital_goods",
    "MARUTI": "auto", "TATAMOTORS": "auto",
    "SUNPHARMA": "pharma", "CIPLA": "pharma",
    "HINDUNILVR": "fmcg", "ITC": "fmcg",
    "NIFTY 50": "index", "NIFTY BANK": "index",
}

# Per-sector driver weights (signed). Sum of |weights| need not be 1 — the
# analyzer normalises. VIX weight is negative (risk-off hurts most longs).
SECTOR_DRIVERS: Dict[str, Dict[str, float]] = {
    "banks": {BANKNIFTY: 1.0, NIFTY: 0.6, USDINR: -0.3, VIX: -0.4, GLOBAL: 0.3, YIELD: -0.2},
    "it": {NIFTY: 0.6, USDINR: 0.6, GLOBAL: 0.7, VIX: -0.4},          # weak INR helps exporters
    "energy": {NIFTY: 0.6, CRUDE: 0.5, VIX: -0.3, GLOBAL: 0.3},        # upstream: crude up = good
    "oil_mktg": {NIFTY: 0.6, CRUDE: -0.5, USDINR: -0.3, VIX: -0.3},    # refiners: crude up = bad
    "telecom": {NIFTY: 0.7, VIX: -0.3},
    "capital_goods": {NIFTY: 0.8, GLOBAL: 0.3, VIX: -0.3},
    "auto": {NIFTY: 0.7, CRUDE: -0.3, USDINR: -0.2, VIX: -0.3},
    "pharma": {NIFTY: 0.5, USDINR: 0.4, GLOBAL: 0.3, VIX: -0.2},       # exporters
    "fmcg": {NIFTY: 0.6, CRUDE: -0.2, VIX: -0.2},                      # defensives
    "index": {NIFTY: 1.0, GLOBAL: 0.4, VIX: -0.5},
    "other": {NIFTY: 0.8, VIX: -0.3, GLOBAL: 0.2},
}

# Optional per-stock overrides (take precedence over the sector map).
STOCK_DRIVERS: Dict[str, Dict[str, float]] = {
    "RELIANCE": {NIFTY: 0.6, CRUDE: 0.35, USDINR: -0.2, VIX: -0.3, GLOBAL: 0.3},
}


def sector_of(symbol: str) -> str:
    return SECTOR_MAP.get(symbol.upper(), "other")


def drivers_for(symbol: str) -> Dict[str, float]:
    """Return the signed driver weights for a symbol (stock override > sector)."""
    sym = symbol.upper()
    if sym in STOCK_DRIVERS:
        return dict(STOCK_DRIVERS[sym])
    return dict(SECTOR_DRIVERS.get(sector_of(sym), SECTOR_DRIVERS["other"]))
