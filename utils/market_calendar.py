"""NSE session timing, holiday awareness and expiry helpers.

The holiday list is loaded from ``config/nse_holidays.txt`` (one ISO date per
line) so it can be updated yearly without touching code. Session windows follow
standard NSE equity hours (IST).
"""
from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from typing import List, Set

from utils.logger import get_logger

logger = get_logger("market_calendar")

# Standard NSE equity session (IST).
PRE_OPEN_START = time(9, 0)
MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)
POST_CLOSE_END = time(16, 0)

# Zerodha auto square-off for intraday MIS is ~15:20 for equity.
MIS_SQUARE_OFF = time(15, 20)

_HOLIDAY_FILE = Path(__file__).resolve().parent.parent / "config" / "nse_holidays.txt"


def _load_holidays() -> Set[date]:
    holidays: Set[date] = set()
    if not _HOLIDAY_FILE.exists():
        logger.warning("Holiday file %s not found; assuming no holidays.", _HOLIDAY_FILE)
        return holidays
    for line in _HOLIDAY_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            holidays.add(date.fromisoformat(line))
        except ValueError:
            logger.warning("Skipping malformed holiday line: %r", line)
    return holidays


_HOLIDAYS = _load_holidays()


def is_trading_day(d: date) -> bool:
    """True if ``d`` is a weekday and not an NSE holiday."""
    if d.weekday() >= 5:  # Sat/Sun
        return False
    return d not in _HOLIDAYS


def is_market_open(now: datetime) -> bool:
    """True if ``now`` falls inside the continuous trading session."""
    if not is_trading_day(now.date()):
        return False
    return MARKET_OPEN <= now.time() < MARKET_CLOSE


def is_pre_open(now: datetime) -> bool:
    return is_trading_day(now.date()) and PRE_OPEN_START <= now.time() < MARKET_OPEN


def minutes_since_open(now: datetime) -> float:
    open_dt = datetime.combine(now.date(), MARKET_OPEN)
    return (now - open_dt).total_seconds() / 60.0


def minutes_to_close(now: datetime) -> float:
    close_dt = datetime.combine(now.date(), MARKET_CLOSE)
    return (close_dt - now).total_seconds() / 60.0


def is_square_off_time(now: datetime, product: str = "MIS") -> bool:
    """True once we've reached the intraday square-off cut-off."""
    if product == "MIS":
        return now.time() >= MIS_SQUARE_OFF
    return now.time() >= MARKET_CLOSE


def last_thursday(year: int, month: int) -> date:
    """Monthly F&O expiry proxy (last Thursday, rolled back over holidays)."""
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    d = nxt
    while True:
        d = date.fromordinal(d.toordinal() - 1)
        if d.weekday() == 3:  # Thursday
            break
    while not is_trading_day(d):
        d = date.fromordinal(d.toordinal() - 1)
    return d


def is_expiry_day(d: date, weekly: bool = True) -> bool:
    """Heuristic expiry check.

    Weekly index options (Nifty/Bank Nifty) historically expire on Thursday;
    treat any Thursday that is a trading day as a weekly-expiry day. Callers use
    this only to *tighten* risk, so a conservative over-flag is acceptable.
    """
    if not is_trading_day(d):
        return False
    if weekly and d.weekday() == 3:
        return True
    return d == last_thursday(d.year, d.month)


def trading_holidays() -> List[date]:
    return sorted(_HOLIDAYS)
