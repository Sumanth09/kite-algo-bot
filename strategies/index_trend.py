"""Nifty / Bank Nifty trend-following (EMA + ADX).

Why high-probability: indices trend more cleanly than single stocks (diversified
away idiosyncratic noise). An EMA cross confirmed by rising ADX filters out the
chop that kills trend systems, keeping you in only strong directional moves.

Regime: trending index days. Instruments: NIFTY 50 / NIFTY BANK (or their
futures / ETFs). Timeframe: 5-15 min. Avoid: low-ADX range days, expiry whipsaw.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features
from utils.helpers import round_to_tick
from utils.types import Side, Signal


class IndexTrendFollowing(Strategy):
    name = "index_trend"
    regime = "trending"
    min_bars = 30

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        fast = int(self._p("fast_ema", 9))
        slow = int(self._p("slow_ema", 21))
        adx_min = float(self._p("adx_min", 20))
        atr_mult = float(self._p("atr_stop_mult", 1.5))
        target_rr = float(self._p("target_rr", 2.0))

        df = ctx.df
        ef = ind.ema(df["close"], fast)
        es = ind.ema(df["close"], slow)
        adx = ind.adx(df, 14).iloc[-1]
        atr_val = ind.atr(df, 14).iloc[-1]
        if es.isna().iloc[-1] or atr_val <= 0 or adx < adx_min:
            return None

        # Fresh cross in the last bar.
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
        feats = build_common_features(
            df, side, ctx.now, df,  # the index is its own confirmation frame
            atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        )
        feats["index_confirmation"] = min(1.0, adx / 40.0)  # ADX-driven conviction
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"Index EMA cross {side.value}, ADX={adx:.1f}",
            meta={"adx": adx, "atr": atr_val},
        )
