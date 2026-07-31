"""Small pure helpers: tick rounding, lot math, backoff, safe casts."""
from __future__ import annotations

import time
from typing import Callable, Optional, TypeVar

T = TypeVar("T")


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    """Round a price to the instrument tick size (NSE equity default 0.05)."""
    if tick_size <= 0:
        return price
    return round(round(price / tick_size) * tick_size, 2)


def floor_to_lot(quantity: int, lot_size: int) -> int:
    """Largest whole-lot quantity not exceeding ``quantity``."""
    if lot_size <= 1:
        return max(0, int(quantity))
    return (int(quantity) // lot_size) * lot_size


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def retry_with_backoff(
    fn: Callable[[], T],
    retries: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    exceptions: tuple = (Exception,),
    on_error: Optional[Callable[[int, Exception], None]] = None,
) -> T:
    """Call ``fn`` with exponential backoff. Re-raises after the last attempt."""
    attempt = 0
    while True:
        try:
            return fn()
        except exceptions as exc:  # noqa: BLE001 - deliberate broad retry
            attempt += 1
            if on_error:
                on_error(attempt, exc)
            if attempt > retries:
                raise
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            time.sleep(delay)
