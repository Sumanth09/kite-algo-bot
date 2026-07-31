"""Intermarket analyzer: turns driver frames into a confirmation score.

For a proposed trade on ``symbol`` with a given ``side``, it:
  1. reads the signed driver weights for that stock/sector,
  2. measures each driver's recent directional bias (normalised return + EMA
     slope) over ``lookback`` bars,
  3. combines weight × direction into a net confirmation in [-1, +1],
  4. flips sign for shorts, and maps to ``intermarket_score`` in [0, 100]
     (50 = neutral), flagging *strong* contradiction for a hard veto.

It also computes a rolling correlation of the symbol vs. each driver for context
and reporting. Missing drivers are simply ignored (graceful degradation).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from analytics import indicators as ind
from intelligence.intermarket.assets import drivers_for
from intelligence.intermarket.connectors import IntermarketSource
from utils.helpers import clamp
from utils.logger import get_logger
from utils.types import Side

logger = get_logger("intermarket")


@dataclass
class IntermarketResult:
    score: float = 50.0                     # 0..100, 50 neutral
    net_confirmation: float = 0.0           # -1..+1 (already side-adjusted)
    contradictory: bool = False             # strong opposition -> veto candidate
    drivers: Dict[str, float] = field(default_factory=dict)   # driver -> direction
    correlations: Dict[str, float] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)


class IntermarketAnalyzer:
    def __init__(self, source: IntermarketSource, lookback: int = 60,
                 contradiction_threshold: float = 25.0):
        self.source = source
        self.lookback = lookback
        self.contradiction_threshold = contradiction_threshold

    # ------------------------------------------------------------------
    def _direction(self, df: pd.DataFrame) -> float:
        """Recent directional bias of a driver in [-1, +1]."""
        close = df["close"] if "close" in df else df.iloc[:, -1]
        if len(close) < 5:
            return 0.0
        window = close.tail(self.lookback + 1)
        ret = (window.iloc[-1] - window.iloc[0]) / max(1e-9, abs(window.iloc[0]))
        ema_fast = ind.ema(close, max(3, self.lookback // 6)).iloc[-1]
        ema_slow = ind.ema(close, max(5, self.lookback // 2)).iloc[-1]
        slope = 0.0
        if ema_slow and not np.isnan(ema_slow):
            slope = (ema_fast - ema_slow) / abs(ema_slow)
        raw = 0.6 * np.tanh(ret * 25.0) + 0.4 * np.tanh(slope * 60.0)
        return float(clamp(raw, -1.0, 1.0))

    def analyze(self, symbol: str, side: Side, now: Optional[datetime] = None,
                symbol_df: Optional[pd.DataFrame] = None) -> IntermarketResult:
        weights = drivers_for(symbol)
        frames = self.source.snapshot(now)
        result = IntermarketResult()
        if not frames or not weights:
            result.reasons.append("no intermarket data")
            return result

        weighted_sum = 0.0
        abs_weight = 0.0
        for driver, weight in weights.items():
            df = frames.get(driver)
            if df is None or df.empty:
                continue
            direction = self._direction(df)
            result.drivers[driver] = round(direction, 3)
            weighted_sum += weight * direction
            abs_weight += abs(weight)
            if symbol_df is not None:
                corr = self._correlation(symbol_df, df)
                if corr is not None:
                    result.correlations[driver] = round(corr, 2)

        if abs_weight == 0:
            result.reasons.append("no overlapping drivers")
            return result

        net = weighted_sum / abs_weight             # -1..+1 (long-oriented)
        aligned = net if side is Side.BUY else -net  # flip for shorts
        result.net_confirmation = round(aligned, 3)
        result.score = round(clamp(50.0 + aligned * 50.0, 0.0, 100.0), 2)
        result.contradictory = result.score <= self.contradiction_threshold

        top = sorted(result.drivers.items(), key=lambda kv: abs(weights.get(kv[0], 0) * kv[1]),
                     reverse=True)[:3]
        drift = ", ".join(f"{d}:{v:+.2f}" for d, v in top)
        if result.contradictory:
            result.reasons.append(f"cross-market contradicts {side.value} ({drift})")
        else:
            result.reasons.append(f"cross-market {result.score:.0f}/100 ({drift})")
        return result

    @staticmethod
    def _correlation(symbol_df: pd.DataFrame, driver_df: pd.DataFrame) -> Optional[float]:
        a = symbol_df["close"].pct_change().dropna()
        b = driver_df["close"].pct_change().dropna()
        joined = pd.concat([a, b], axis=1, join="inner").dropna()
        if len(joined) < 10:
            return None
        c = joined.iloc[:, 0].corr(joined.iloc[:, 1])
        return None if pd.isna(c) else float(c)

    # ------------------------------------------------------------------
    def cross_asset_bias(self, now: Optional[datetime] = None) -> float:
        """Aggregate risk-on/off bias across drivers in [-1, +1] (for context)."""
        from intelligence.intermarket.assets import GLOBAL, NIFTY, VIX
        frames = self.source.snapshot(now)
        score, n = 0.0, 0
        for drv, sign in ((NIFTY, 1.0), (GLOBAL, 1.0), (VIX, -1.0)):
            df = frames.get(drv)
            if df is not None and not df.empty:
                score += sign * self._direction(df)
                n += 1
        return round(score / n, 3) if n else 0.0
