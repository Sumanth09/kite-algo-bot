"""Dynamic NSE index universes.

Index membership is fetched from the official NSE Indices constituent CSVs and
cached locally. No constituent symbols are embedded in this module. A stale
cache is used only when NSE is temporarily unavailable; if neither source nor
cache is available, resolution fails loudly instead of silently using an old
or partial universe.
"""
from __future__ import annotations

import csv
import io
import time
from pathlib import Path
from typing import Dict, List, Union

import requests

_ROOT = Path(__file__).resolve().parent.parent
_CACHE_DIR = _ROOT / "data" / "cache"
_CACHE_TTL_SECONDS = 24 * 60 * 60
_INDEX_URLS = {
    "nifty50": "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv",
    "nifty_next_50": "https://www.niftyindices.com/IndexConstituent/ind_niftynext50list.csv",
    "nifty100": "https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv",
    "nifty500": "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
}
_PRESET_ALIASES = {
    "nifty50": "nifty50",
    "niftynext50": "nifty_next_50",
    "nifty100": "nifty100",
    "nifty500": "nifty500",
}
_last_status: Dict[str, dict] = {}


def _key(value: str) -> str:
    return str(value).strip().lower().replace(" ", "").replace("-", "").replace("_", "")


def _cache_path(preset: str) -> Path:
    return _CACHE_DIR / f"universe_{preset}.csv"


def _parse_constituents(payload: str) -> List[str]:
    reader = csv.DictReader(io.StringIO(payload.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("NSE constituent CSV has no header.")
    columns = {name.strip().lower(): name for name in reader.fieldnames}
    symbol_col = columns.get("symbol")
    if not symbol_col:
        raise ValueError("NSE constituent CSV is missing the Symbol column.")
    series_col = columns.get("series")
    symbols = []
    for row in reader:
        symbol = (row.get(symbol_col) or "").strip().upper()
        series = (row.get(series_col) or "EQ").strip().upper() if series_col else "EQ"
        # NSE index constituent files can include EQ, BE (trade-to-trade)
        # and RR (REIT/InvIT units); all remain index constituents.
        if symbol and series in ("EQ", "BE", "RR"):
            symbols.append(symbol)
    result = list(dict.fromkeys(symbols))
    if len(result) < 45:
        raise ValueError(f"Constituent response looks incomplete ({len(result)} symbols).")
    return result


def _read_cache(preset: str) -> List[str]:
    path = _cache_path(preset)
    if not path.exists():
        return []
    try:
        return _parse_constituents(path.read_text(encoding="utf-8"))
    except Exception:
        return []


def resolve_universe(value: Union[str, List[str]], refresh: bool = False) -> List[str]:
    """Resolve a named NSE index preset dynamically, or pass through a custom list."""
    if not isinstance(value, str):
        return list(dict.fromkeys(str(s).strip().upper() for s in (value or []) if str(s).strip()))
    key = _PRESET_ALIASES.get(_key(value))
    if not key:
        return []
    path = _cache_path(key)
    cached = _read_cache(key)
    fresh = cached and path.exists() and (time.time() - path.stat().st_mtime) < _CACHE_TTL_SECONDS
    if fresh and not refresh:
        _last_status[key] = {"source": "local_cache", "count": len(cached),
                             "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))}
        return cached
    try:
        response = requests.get(
            _INDEX_URLS[key],
            headers={"User-Agent": "Mozilla/5.0", "Accept": "text/csv,*/*"},
            timeout=20,
        )
        response.raise_for_status()
        symbols = _parse_constituents(response.content.decode("utf-8-sig"))
        # NIFTY 500 must contain approximately 500 equity constituents.
        if key == "nifty500" and not 450 <= len(symbols) <= 550:
            raise ValueError(f"NIFTY 500 constituent count is unexpected: {len(symbols)}.")
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(response.content.decode("utf-8-sig"), encoding="utf-8")
        _last_status[key] = {"source": "NSE Indices live CSV", "count": len(symbols),
                             "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        return symbols
    except Exception as exc:
        if cached:
            _last_status[key] = {"source": "stale local cache", "count": len(cached),
                                 "warning": str(exc),
                                 "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(path.stat().st_mtime))}
            return cached
        _last_status[key] = {"source": "unavailable", "count": 0, "error": str(exc)}
        raise RuntimeError(f"Could not load {key} constituents from NSE Indices and no cached copy exists: {exc}") from exc


def preset_names() -> List[str]:
    return ["nifty50", "nifty_next_50", "nifty100", "nifty500"]


def universe_status(preset: str) -> dict:
    key = _PRESET_ALIASES.get(_key(preset), "")
    if not key:
        return {"preset": "custom", "source": "manual", "count": 0}
    if key not in _last_status:
        try:
            resolve_universe(key)
        except Exception:
            pass
    return {"preset": key, **_last_status.get(key, {"source": "not_loaded", "count": 0})}
