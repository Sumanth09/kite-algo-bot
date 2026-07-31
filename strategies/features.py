"""Shared feature builders used by strategies to populate ``Signal.features``.

Each feature is normalised to roughly 0..1 (higher = better quality) so the
scoring engine can combine them with configurable weights. Keeping this logic
in one place keeps strategies terse and their scoring consistent.
"""
from __future__ import annotations

from datetime import datetime
from typing import Dict, Optional

import numpy as np
import pandas as pd

from analytics import indicators as ind
from utils.helpers import clamp
from utils.market_calendar import minutes_since_open, minutes_to_close
from utils.types import Side


def trend_alignment(df: pd.DataFrame, side: Side, fast: int = 9, slow: int = 21) -> float:
    ef, es = ind.ema(df["close"], fast), ind.ema(df["close"], slow)
    if len(df) < slow or pd.isna(es.iloc[-1]):
        return 0.5
    spread = (ef.iloc[-1] - es.iloc[-1]) / es.iloc[-1]
    aligned = spread if side is Side.BUY else -spread
    return clamp(0.5 + aligned * 40.0, 0.0, 1.0)


def volume_confirmation(df: pd.DataFrame, period: int = 20) -> float:
    rvol = ind.relative_volume(df["volume"], period).iloc[-1]
    return clamp((rvol - 0.8) / 1.7, 0.0, 1.0)  # 0.8->0, 2.5->~1


def vwap_alignment(df: pd.DataFrame, side: Side) -> float:
    try:
        vw = ind.vwap(df).iloc[-1]
    except Exception:  # noqa: BLE001
        return 0.5
    if pd.isna(vw) or vw == 0:
        return 0.5
    price = df["close"].iloc[-1]
    rel = (price - vw) / vw
    good = rel if side is Side.BUY else -rel
    return clamp(0.5 + good * 60.0, 0.0, 1.0)


def index_confirmation(index_df: Optional[pd.DataFrame], side: Side) -> float:
    if index_df is None or len(index_df) < 21:
        return 0.5
    ef = ind.ema(index_df["close"], 9).iloc[-1]
    es = ind.ema(index_df["close"], 21).iloc[-1]
    if pd.isna(es):
        return 0.5
    bullish = ef > es
    if side is Side.BUY:
        return 0.85 if bullish else 0.25
    return 0.85 if not bullish else 0.25


def candle_quality(df: pd.DataFrame, side: Side) -> float:
    last = df.iloc[-1]
    rng = last["high"] - last["low"]
    if rng <= 0:
        return 0.5
    body = abs(last["close"] - last["open"])
    body_ratio = body / rng
    direction_ok = (last["close"] >= last["open"]) if side is Side.BUY else (last["close"] <= last["open"])
    return clamp(body_ratio, 0.0, 1.0) * (1.0 if direction_ok else 0.4)


def breakout_quality(df: pd.DataFrame, level: float, side: Side, atr_val: float) -> float:
    if atr_val <= 0:
        return 0.5
    price = df["close"].iloc[-1]
    dist = (price - level) if side is Side.BUY else (level - price)
    return clamp(dist / atr_val, 0.0, 1.0)


def time_of_day(now: datetime, avoid_first: int = 5) -> float:
    since = minutes_since_open(now)
    to_close = minutes_to_close(now)
    if since < avoid_first or to_close < 20:
        return 0.2
    # Favour the trending windows: 9:30-11:00 and 13:30-14:45.
    if since <= 105 or (270 <= since <= 330):
        return 1.0
    return 0.6


def volatility_regime(df: pd.DataFrame, period: int = 14) -> float:
    a = ind.atr(df, period).iloc[-1]
    price = df["close"].iloc[-1]
    if pd.isna(a) or price == 0:
        return 0.5
    atr_pct = a / price * 100.0
    # Sweet spot ~0.3%-1.2% per bar for intraday; too calm or too wild -> lower.
    if atr_pct < 0.1:
        return 0.3
    if atr_pct > 2.5:
        return 0.3
    return clamp(1.0 - abs(atr_pct - 0.7) / 1.8, 0.2, 1.0)


def liquidity_quality(df: pd.DataFrame, min_turnover: float = 5e6) -> float:
    """Rough turnover-based liquidity proxy (price * avg volume)."""
    avg_vol = df["volume"].tail(20).mean()
    turnover = avg_vol * df["close"].iloc[-1]
    return clamp(turnover / min_turnover, 0.0, 1.0)


def risk_reward_feature(rr: float, target_rr: float = 2.0) -> float:
    return clamp(rr / (target_rr * 1.5), 0.0, 1.0)


def finalize_swing_features(feats: Dict[str, float]) -> Dict[str, float]:
    """Neutralise intraday-only features for daily-bar swing signals.

    Time-of-day is irrelevant on daily bars, and daily ATR% is naturally higher
    than the intraday sweet-spot, so we stop those two features from unfairly
    dragging the technical score for swing setups.
    """
    feats["time_of_day"] = 1.0
    feats["volatility_regime"] = max(feats.get("volatility_regime", 0.5), 0.65)
    return feats


def build_common_features(
    df: pd.DataFrame,
    side: Side,
    now: datetime,
    index_df: Optional[pd.DataFrame],
    breakout_level: Optional[float] = None,
    atr_val: float = 0.0,
    rr: float = 0.0,
    target_rr: float = 2.0,
) -> Dict[str, float]:
    feats = {
        "trend_alignment": trend_alignment(df, side),
        "volume_confirmation": volume_confirmation(df),
        "vwap_alignment": vwap_alignment(df, side),
        "index_confirmation": index_confirmation(index_df, side),
        "candle_quality": candle_quality(df, side),
        "time_of_day": time_of_day(now),
        "volatility_regime": volatility_regime(df),
        "liquidity_quality": liquidity_quality(df),
        "risk_reward": risk_reward_feature(rr, target_rr),
    }
    if breakout_level is not None:
        feats["breakout_quality"] = breakout_quality(df, breakout_level, side, atr_val)
    else:
        feats["breakout_quality"] = 0.5
    return feats
