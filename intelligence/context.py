"""Market context engine.

Synthesises index trend, sector trend, global sentiment, commodity/currency
trend, the event-risk calendar and the intraday regime into a single
``MarketContext`` snapshot that is attached to every ``StrategyContext`` *before*
any trade is considered. Strategies and the decision engine read it; nobody
recomputes it per-strategy.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Optional

import numpy as np
import pandas as pd

from analytics import indicators as ind
from intelligence.intermarket.analyzer import IntermarketAnalyzer
from intelligence.intermarket.assets import (BANKNIFTY, CRUDE, GLOBAL, GOLD, NIFTY,
                                             USDINR, VIX, sector_of)
from utils.helpers import clamp
from utils.logger import get_logger
from utils.market_calendar import minutes_since_open, minutes_to_close
from utils.types import Side

logger = get_logger("context")


@dataclass
class MarketContext:
    now: datetime
    market_regime: str = "unknown"          # bullish_trend|bearish_trend|range|volatile
    sentiment_regime: str = "neutral"       # risk_on|risk_off|neutral
    event_risk_level: str = "low"           # low|elevated|high
    cross_asset_bias: str = "mixed"         # positive|negative|mixed
    commodity_trend: str = "flat"
    currency_trend: str = "flat"
    intraday_regime: str = "normal"         # open_drive|normal|late_session|chop
    sector_regimes: Dict[str, str] = field(default_factory=dict)
    # numeric backing values
    nifty_direction: float = 0.0
    cross_asset_value: float = 0.0
    event_risk_value: float = 0.0

    def sector_regime(self, symbol: str) -> str:
        return self.sector_regimes.get(sector_of(symbol), self.market_regime)

    def regime_score(self, side: Side, symbol: str) -> float:
        """0..100 alignment of the broad regime with the proposed trade."""
        base = 50.0
        want_long = side is Side.BUY
        # Market regime.
        if self.market_regime == "bullish_trend":
            base += 18 if want_long else -18
        elif self.market_regime == "bearish_trend":
            base += -18 if want_long else 18
        elif self.market_regime == "volatile":
            base -= 8
        # Cross-asset bias.
        base += (self.cross_asset_value if want_long else -self.cross_asset_value) * 18
        # Sentiment regime.
        if self.sentiment_regime == "risk_off":
            base += -10 if want_long else 8
        elif self.sentiment_regime == "risk_on":
            base += 8 if want_long else -8
        # Sector regime.
        sr = self.sector_regime(symbol)
        if sr == "bullish_trend":
            base += 8 if want_long else -8
        elif sr == "bearish_trend":
            base += -8 if want_long else 8
        # Event-risk drag.
        if self.event_risk_level == "high":
            base -= 10
        elif self.event_risk_level == "elevated":
            base -= 4
        return round(clamp(base, 0.0, 100.0), 2)

    def to_log(self) -> Dict[str, object]:
        return {
            "market_regime": self.market_regime,
            "sentiment_regime": self.sentiment_regime,
            "event_risk_level": self.event_risk_level,
            "cross_asset_bias": self.cross_asset_bias,
            "commodity_trend": self.commodity_trend,
            "currency_trend": self.currency_trend,
            "intraday_regime": self.intraday_regime,
        }


class MarketContextEngine:
    def __init__(self, intermarket: Optional[IntermarketAnalyzer] = None,
                 event_intel=None, universe=None):
        self.intermarket = intermarket
        self.event_intel = event_intel
        self.universe = universe or []
        self._cache_key: Optional[datetime] = None
        self._cache: Optional[MarketContext] = None

    # ------------------------------------------------------------------
    def build(self, now: datetime,
              index_frames: Optional[Dict[str, pd.DataFrame]] = None) -> MarketContext:
        """Compute (and cache per-timestamp) the market context snapshot."""
        if self._cache is not None and self._cache_key == now:
            return self._cache

        ctx = MarketContext(now=now)
        frames = self._driver_frames(now, index_frames)

        ctx.nifty_direction = self._dir(frames.get(NIFTY))
        ctx.market_regime = self._regime(frames.get(NIFTY))
        ctx.sector_regimes = self._sector_regimes(frames)
        ctx.sentiment_regime, ctx.cross_asset_value = self._sentiment(frames)
        ctx.cross_asset_bias = (
            "positive" if ctx.cross_asset_value > 0.15
            else "negative" if ctx.cross_asset_value < -0.15 else "mixed"
        )
        ctx.commodity_trend = self._trend_word(self._dir(frames.get(CRUDE)))
        ctx.currency_trend = self._trend_word(self._dir(frames.get(USDINR)))
        ctx.intraday_regime = self._intraday(now, frames.get(NIFTY))
        ctx.event_risk_value, ctx.event_risk_level = self._event_risk(now)

        self._cache, self._cache_key = ctx, now
        return ctx

    # ------------------------------------------------------------------
    def _driver_frames(self, now, index_frames) -> Dict[str, pd.DataFrame]:
        frames: Dict[str, pd.DataFrame] = {}
        if self.intermarket is not None:
            try:
                frames.update(self.intermarket.source.snapshot(now))
            except Exception as exc:  # noqa: BLE001
                logger.warning("intermarket snapshot failed: %s", exc)
        if index_frames:
            for k, v in index_frames.items():
                frames.setdefault(k, v)
        return frames

    @staticmethod
    def _dir(df: Optional[pd.DataFrame], lookback: int = 40) -> float:
        if df is None or df.empty or "close" not in df:
            return 0.0
        close = df["close"].tail(lookback + 1)
        if len(close) < 5:
            return 0.0
        ret = (close.iloc[-1] - close.iloc[0]) / max(1e-9, abs(close.iloc[0]))
        return float(clamp(np.tanh(ret * 25.0), -1.0, 1.0))

    def _regime(self, df: Optional[pd.DataFrame]) -> str:
        if df is None or len(df) < 30:
            return "unknown"
        ef = ind.ema(df["close"], 9).iloc[-1]
        es = ind.ema(df["close"], 21).iloc[-1]
        adx = ind.adx(df, 14).iloc[-1]
        atr_pct = ind.atr(df, 14).iloc[-1] / max(1e-9, df["close"].iloc[-1]) * 100
        if atr_pct > 2.0:
            return "volatile"
        if adx < 18:
            return "range"
        return "bullish_trend" if ef >= es else "bearish_trend"

    def _sector_regimes(self, frames: Dict[str, pd.DataFrame]) -> Dict[str, str]:
        out = {}
        if BANKNIFTY in frames:
            out["banks"] = self._regime(frames[BANKNIFTY])
        return out

    def _sentiment(self, frames: Dict[str, pd.DataFrame]):
        score, n = 0.0, 0
        for drv, sign in ((NIFTY, 1.0), (GLOBAL, 1.0), (VIX, -1.0), (GOLD, -0.5)):
            if drv in frames:
                score += sign * self._dir(frames[drv]); n += 1
        val = score / n if n else 0.0
        regime = "risk_on" if val > 0.2 else "risk_off" if val < -0.2 else "neutral"
        return regime, round(val, 3)

    @staticmethod
    def _trend_word(direction: float) -> str:
        return "up" if direction > 0.15 else "down" if direction < -0.15 else "flat"

    def _intraday(self, now: datetime, nifty: Optional[pd.DataFrame]) -> str:
        since = minutes_since_open(now)
        to_close = minutes_to_close(now)
        if since <= 30:
            return "open_drive"
        if to_close <= 45:
            return "late_session"
        if nifty is not None and len(nifty) >= 20:
            adx = ind.adx(nifty, 14).iloc[-1]
            if adx < 15:
                return "chop"
        return "normal"

    def _event_risk(self, now: datetime):
        if self.event_intel is None:
            return 0.0, "low"
        try:
            val = self.event_intel.market_event_risk(now, self.universe)
        except Exception as exc:  # noqa: BLE001
            logger.warning("event risk calc failed: %s", exc)
            return 0.0, "low"
        level = "high" if val >= 70 else "elevated" if val >= 40 else "low"
        return val, level
