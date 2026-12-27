"""VWAP Pullback (trend-continuation).

Why high-probability: institutions benchmark to VWAP, so in a trending stock the
first pullback to VWAP is a low-risk continuation entry — you buy the dip in an
uptrend right where big buyers defend. Tight stop just beyond VWAP gives a
favourable reward:risk.

Regime: intraday trend. Instruments: liquid large-caps. Timeframe: 3-5 min.
Avoid: price far from VWAP (chasing), choppy/rangebound tape.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features
from utils.helpers import round_to_tick
from utils.types import Side, Signal


class VwapPullback(Strategy):
    name = "vwap_pullback"
    regime = "intraday_trend"
    min_bars = 25

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        trend_ema = int(self._p("trend_ema", 20))
        atr_mult = float(self._p("atr_stop_mult", 1.2))
        target_rr = float(self._p("target_rr", 1.8))
        max_dist_atr = float(self._p("max_dist_atr", 0.5))

        df = ctx.df
        vw = ind.vwap(df)
        ema = ind.ema(df["close"], trend_ema)
        atr_val = ind.atr(df, 14).iloc[-1]
        if atr_val <= 0 or vw.isna().iloc[-1] or ema.isna().iloc[-1]:
            return None

        price = ctx.price
        vwap_now = vw.iloc[-1]
        dist_atr = abs(price - vwap_now) / atr_val

        uptrend = price > ema.iloc[-1] and vwap_now < price
        downtrend = price < ema.iloc[-1] and vwap_now > price

        # Require a pullback that has just tagged VWAP (within max_dist_atr) and
        # a reclaim candle in the trend direction.
        last, prev = df.iloc[-1], df.iloc[-2]
        side = None
        if uptrend and dist_atr <= max_dist_atr and last["close"] > vwap_now and prev["low"] <= vw.iloc[-2]:
            side = Side.BUY
            stop = round_to_tick(vwap_now - atr_mult * atr_val)
        elif downtrend and dist_atr <= max_dist_atr and last["close"] < vwap_now and prev["high"] >= vw.iloc[-2]:
            side = Side.SELL
            stop = round_to_tick(vwap_now + atr_mult * atr_val)
        if side is None:
            return None

        if side is Side.BUY and ctx.meta.get("paper_mode", False):
            from strategies.quality import long_entry_quality
            ok, _, _ = long_entry_quality(df, ctx.index_frame("NIFTY 50"), price, ema.iloc[-1], atr_val, pullback=True)
            if not ok:
                return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        feats = build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        )
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"VWAP pullback {side.value}, dist={dist_atr:.2f} ATR",
            meta={"vwap": vwap_now, "atr": atr_val},
        )
