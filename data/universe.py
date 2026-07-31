"""Index universe presets so you can trade a whole index without hand-picking.

``NIFTY_50`` and ``NIFTY_NEXT_50`` combine into ``NIFTY_100``. Membership drifts
as NSE rebalances — VERIFY against the official NSE index factsheet periodically
and edit these lists (they are plain NSE trading symbols).

Use in config as either a preset name (``universe_preset: nifty100``) or an
explicit list (``universe: [RELIANCE, INFY, ...]``).
"""
from __future__ import annotations

from typing import List, Union

NIFTY_50: List[str] = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "BPCL", "BRITANNIA", "CIPLA", "COALINDIA", "DRREDDY",
    "EICHERMOT", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE",
    "HEROMOTOCO", "HINDALCO", "HINDUNILVR", "ICICIBANK", "INDUSINDBK",
    "INFY", "ITC", "JSWSTEEL", "KOTAKBANK", "LT",
    "LTIM", "M&M", "MARUTI", "NESTLEIND", "NTPC",
    "ONGC", "POWERGRID", "RELIANCE", "SBILIFE", "SBIN",
    "SHRIRAMFIN", "SUNPHARMA", "TCS", "TATACONSUM", "TATAMOTORS",
    "TATASTEEL", "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
]

NIFTY_NEXT_50: List[str] = [
    "ABB", "ADANIENSOL", "ADANIGREEN", "ADANIPOWER", "ALKEM",
    "AMBUJACEM", "DMART", "BAJAJHLDNG", "BANKBARODA", "BERGEPAINT",
    "BOSCHLTD", "CANBK", "CGPOWER", "CHOLAFIN", "COLPAL",
    "DABUR", "DIVISLAB", "DLF", "GAIL", "GODREJCP",
    "HAVELLS", "HDFCAMC", "HINDPETRO", "ICICIGI", "ICICIPRULI",
    "INDHOTEL", "INDIGO", "IOC", "IRFC", "JINDALSTEL",
    "JIOFIN", "JSWENERGY", "LICI", "LODHA", "MARICO",
    "MOTHERSON", "MUTHOOTFIN", "NAUKRI", "PIDILITIND", "PIIND",
    "PFC", "PNB", "RECLTD", "SIEMENS", "SRF",
    "TATAPOWER", "TORNTPHARM", "TVSMOTOR", "UNITDSPR", "VBL",
    "VEDL", "ZYDUSLIFE",
]

# Deduplicated union, order-stable.
NIFTY_100: List[str] = list(dict.fromkeys(NIFTY_50 + NIFTY_NEXT_50))

PRESETS = {
    "nifty50": NIFTY_50,
    "nifty_next_50": NIFTY_NEXT_50,
    "nifty100": NIFTY_100,
}


def resolve_universe(value: Union[str, List[str]]) -> List[str]:
    """Turn a preset name OR an explicit list into a symbol list."""
    if isinstance(value, str):
        key = value.strip().lower().replace(" ", "").replace("-", "")
        return list(PRESETS.get(key, []))
    return list(value or [])


def preset_names() -> List[str]:
    return list(PRESETS.keys())
