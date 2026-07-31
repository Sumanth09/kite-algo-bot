"""Swing-trading strategies (daily bars, multi-day holds).

A deliberately small, simple set — three complementary, high-probability swing
setups that carry overnight on CNC (delivery). They share the same Signal /
scoring / risk / decision path as the intraday strategies, so the event and
intermarket intelligence apply unchanged. Only the timeframe (daily) and holding
horizon (days–weeks) differ.

  * SwingPullback   — buy the dip in an established uptrend (trend + EMA reclaim)
  * SwingBreakout   — N-day range breakout on above-average volume
  * SwingMomentum   — EMA regime with ADX, ride with an ATR trail

All three set ``styles = ("swing",)`` so the registry only builds them when the
active style is swing.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features, finalize_swing_features
from utils.helpers import round_to_tick
from utils.types import Side, Signal


class SwingPullback(Strategy):
    name = "swing_pullback"
    regime = "uptrend_pullback"
    styles = ("swing",)
    min_bars = 60

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        trend_ema = int(self._p("trend_ema", 50))
        pull_ema = int(self._p("pullback_ema", 20))
        atr_mult = float(self._p("atr_stop_mult", 1.5))
        target_rr = float(self._p("target_rr", 2.5))
        swing_low_lookback = int(self._p("swing_lookback", 10))

        df = ctx.df
        ema_t = ind.ema(df["close"], trend_ema)
        ema_p = ind.ema(df["close"], pull_ema)
        atr_val = ind.atr(df, 14).iloc[-1]
        if ema_t.isna().iloc[-1] or ema_p.isna().iloc[-1] or atr_val <= 0:
            return None

        price = ctx.price
        last, prev = df.iloc[-1], df.iloc[-2]
        rising_trend = ema_t.iloc[-1] > ema_t.iloc[-5]
        falling_trend = ema_t.iloc[-1] < ema_t.iloc[-5]

        side = None
        if price > ema_t.iloc[-1] and rising_trend and prev["low"] <= ema_p.iloc[-2] and last["close"] > ema_p.iloc[-1]:
            side = Side.BUY
            swing_low = df["low"].tail(swing_low_lookback).min()
            stop = round_to_tick(min(swing_low, price - atr_mult * atr_val))
        elif price < ema_t.iloc[-1] and falling_trend and prev["high"] >= ema_p.iloc[-2] and last["close"] < ema_p.iloc[-1]:
            side = Side.SELL
            swing_high = df["high"].tail(swing_low_lookback).max()
            stop = round_to_tick(max(swing_high, price + atr_mult * atr_val))
        if side is None:
            return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        feats = finalize_swing_features(build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        ))
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"Swing pullback {side.value} to EMA{pull_ema} in EMA{trend_ema} trend",
            meta={"atr": atr_val, "ema_trend": ema_t.iloc[-1]},
        )


class SwingBreakout(Strategy):
    name = "swing_breakout"
    regime = "range_to_trend"
    styles = ("swing",)
    min_bars = 30

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        lookback = int(self._p("lookback", 20))
        min_rvol = float(self._p("min_rvol", 1.3))
        atr_mult = float(self._p("atr_stop_mult", 1.5))
        target_rr = float(self._p("target_rr", 3.0))

        df = ctx.df
        if len(df) < lookback + 2:
            return None
        window = df.iloc[-(lookback + 1):-1]
        hi, lo = window["high"].max(), window["low"].min()
        atr_val = ind.atr(df, 14).iloc[-1]
        rvol = ind.relative_volume(df["volume"], lookback).iloc[-1]
        if atr_val <= 0 or rvol < min_rvol:
            return None

        price = ctx.price
        side = None
        if price > hi:
            side = Side.BUY
            stop = round_to_tick(max(lo, price - atr_mult * atr_val))
        elif price < lo:
            side = Side.SELL
            stop = round_to_tick(min(hi, price + atr_mult * atr_val))
        if side is None:
            return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        level = hi if side is Side.BUY else lo
        feats = finalize_swing_features(build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            breakout_level=level, atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        ))
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"Swing {lookback}d breakout {side.value} of {level:.2f}, RVOL={rvol:.1f}",
            meta={"level": level, "atr": atr_val, "rvol": rvol},
        )


class SwingMomentum(Strategy):
    name = "swing_momentum"
    regime = "trending"
    styles = ("swing",)
    min_bars = 60

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        fast = int(self._p("fast_ema", 20))
        slow = int(self._p("slow_ema", 50))
        adx_min = float(self._p("adx_min", 18))
        atr_mult = float(self._p("atr_stop_mult", 2.0))
        target_rr = float(self._p("target_rr", 3.0))

        df = ctx.df
        ef = ind.ema(df["close"], fast)
        es = ind.ema(df["close"], slow)
        adx = ind.adx(df, 14).iloc[-1]
        atr_val = ind.atr(df, 14).iloc[-1]
        if es.isna().iloc[-1] or atr_val <= 0 or adx < adx_min:
            return None

        crossed_up = ef.iloc[-2] <= es.iloc[-2] and ef.iloc[-1] > es.iloc[-1]
        crossed_dn = ef.iloc[-2] >= es.iloc[-2] and ef.iloc[-1] < es.iloc[-1]
        side = Side.BUY if crossed_up else Side.SELL if crossed_dn else None
        if side is None:
            return None

        price = ctx.price
        stop = round_to_tick(price - side.sign * atr_mult * atr_val)
        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        feats = finalize_swing_features(build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        ))
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"Swing momentum {side.value} EMA{fast}/{slow} cross, ADX={adx:.0f}",
            meta={"atr": atr_val, "adx": adx},
        )
