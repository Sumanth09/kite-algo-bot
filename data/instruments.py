"""Instrument metadata: tick size, lot size, token lookup, liquidity filter.

For live use, ``InstrumentMaster.load_from_kite`` pulls the daily instrument
dump. For paper/backtest a static defaults table is enough.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from utils.logger import get_logger

logger = get_logger("instruments")

# Sensible NSE defaults; F&O lot sizes change periodically — refresh from Kite.
_DEFAULT_TICK = 0.05
_INDEX_LOTS = {"NIFTY 50": 75, "NIFTY BANK": 15}


@dataclass
class Instrument:
    symbol: str
    token: int
    tick_size: float = _DEFAULT_TICK
    lot_size: int = 1
    exchange: str = "NSE"
    segment: str = "EQ"


class InstrumentMaster:
    """Symbol -> Instrument registry."""

    def __init__(self) -> None:
        self._by_symbol: Dict[str, Instrument] = {}

    def register(self, inst: Instrument) -> None:
        self._by_symbol[inst.symbol] = inst

    def get(self, symbol: str) -> Optional[Instrument]:
        return self._by_symbol.get(symbol)

    def tick_size(self, symbol: str) -> float:
        inst = self._by_symbol.get(symbol)
        return inst.tick_size if inst else _DEFAULT_TICK

    def lot_size(self, symbol: str) -> int:
        inst = self._by_symbol.get(symbol)
        if inst:
            return inst.lot_size
        return _INDEX_LOTS.get(symbol, 1)

    def token(self, symbol: str) -> Optional[int]:
        inst = self._by_symbol.get(symbol)
        return inst.token if inst else None

    def symbols(self) -> List[str]:
        return list(self._by_symbol)

    # ---------- loaders ----------
    def load_defaults(self, symbols: List[str], start_token: int = 100000) -> None:
        """Register symbols with default metadata (paper/backtest)."""
        for i, sym in enumerate(symbols):
            self.register(
                Instrument(
                    symbol=sym,
                    token=start_token + i,
                    lot_size=_INDEX_LOTS.get(sym, 1),
                    segment="INDEX" if sym in _INDEX_LOTS else "EQ",
                )
            )

    def load_from_kite(self, kite, symbols: Optional[List[str]] = None,
                       exchanges: tuple = ("NSE",)) -> None:
        """Populate from Kite's instrument dump across one or more exchanges.

        ``NSE`` covers cash equity *and* index instruments (e.g. ``NIFTY 50``,
        ``NIFTY BANK`` — their live ticks/history come through the same feed).
        """
        wanted = set(symbols) if symbols else None
        loaded = 0
        for exch in exchanges:
            try:
                dump = kite._kite.instruments(exch)  # noqa: SLF001 intentional
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to load Kite instruments for %s: %s", exch, exc)
                continue
            for row in dump:
                sym = row["tradingsymbol"]
                if wanted and sym not in wanted:
                    continue
                self.register(
                    Instrument(
                        symbol=sym,
                        token=int(row["instrument_token"]),
                        tick_size=float(row.get("tick_size", _DEFAULT_TICK)) or _DEFAULT_TICK,
                        lot_size=int(row.get("lot_size", 1)) or 1,
                        exchange=row.get("exchange", exch),
                        segment=row.get("segment", "EQ"),
                    )
                )
                loaded += 1
        logger.info("Loaded %d instruments from Kite (%s).", loaded, ",".join(exchanges))

    def load_drivers_from_kite(self, kite, driver_map: Dict[str, str]) -> List[str]:
        """Register intermarket drivers under their *canonical* names.

        ``driver_map`` maps a canonical driver (e.g. ``USDINR``, ``CRUDEOIL``) to
        an ``"EXCHANGE:TRADINGSYMBOL"`` string (e.g. ``"CDS:USDINR25JULFUT"``,
        ``"MCX:CRUDEOIL25JULFUT"``). Bare values default to the NSE exchange.
        Returns the list of canonical drivers that were successfully resolved so
        the caller can subscribe/seed exactly those.
        """
        by_exch: Dict[str, Dict[str, str]] = {}
        for canon, val in (driver_map or {}).items():
            exch, tsym = val.split(":", 1) if ":" in val else ("NSE", val)
            by_exch.setdefault(exch.upper(), {})[tsym] = canon

        resolved: List[str] = []
        for exch, tmap in by_exch.items():
            try:
                dump = kite._kite.instruments(exch)  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                logger.warning("Driver instrument load failed for %s: %s", exch, exc)
                continue
            for row in dump:
                tsym = row["tradingsymbol"]
                if tsym in tmap:
                    canon = tmap[tsym]
                    self.register(Instrument(
                        symbol=canon, token=int(row["instrument_token"]),
                        tick_size=float(row.get("tick_size", _DEFAULT_TICK)) or _DEFAULT_TICK,
                        lot_size=int(row.get("lot_size", 1)) or 1,
                        exchange=exch, segment=row.get("segment", ""),
                    ))
                    resolved.append(canon)
        missing = set(driver_map or {}) - set(resolved)
        if missing:
            logger.warning("Unresolved intermarket drivers (skipped): %s", ", ".join(sorted(missing)))
        return resolved
