"""Gap-and-Go momentum.

Why high-probability: a stock gapping up on news/volume that then holds above
its opening range shows genuine demand imbalance; momentum tends to persist for
the first hour. The gap must be meaningful but not exhausted, and volume must
confirm — otherwise gaps fade (gap-fill).

Regime: momentum open. Instruments: liquid movers. Timeframe: 1-5 min.
Avoid: oversized exhaustion gaps, low RVOL, gaps into obvious resistance.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features
from utils.helpers import round_to_tick
from utils.market_calendar import minutes_since_open
from utils.types import Side, Signal


class GapAndGo(Strategy):
    name = "gap_and_go"
    regime = "momentum_open"
    min_bars = 6

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        min_gap = float(self._p("min_gap_pct", 1.0))
        max_gap = float(self._p("max_gap_pct", 6.0))
        min_rvol = float(self._p("min_rvol", 2.0))
        atr_mult = float(self._p("atr_stop_mult", 1.0))
        target_rr = float(self._p("target_rr", 2.0))

        if ctx.prev_close is None or ctx.prev_close <= 0:
            return None
        since_open = minutes_since_open(ctx.now)
        if since_open < 3 or since_open > 60:  # first hour only
            return None

        df = ctx.df
        day = df[df.index.normalize() == df.index[-1].normalize()]
        if day.empty:
            return None
        day_open = float(day["open"].iloc[0])
        gap_pct = (day_open - ctx.prev_close) / ctx.prev_close * 100.0
        rvol = ind.relative_volume(df["volume"], 20).iloc[-1]
        atr_val = ind.atr(df, 14).iloc[-1]
        if atr_val <= 0 or rvol < min_rvol:
            return None

        price = ctx.price
        or_high = day["high"].iloc[: min(len(day), 5)].max()
        or_low = day["low"].iloc[: min(len(day), 5)].min()

        side = None
        if min_gap <= gap_pct <= max_gap and price > or_high:
            side = Side.BUY
            stop = round_to_tick(max(day_open, price - atr_mult * atr_val))
        elif -max_gap <= gap_pct <= -min_gap and price < or_low:
            side = Side.SELL
            stop = round_to_tick(min(day_open, price + atr_mult * atr_val))
        if side is None:
            return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        level = or_high if side is Side.BUY else or_low
        feats = build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            breakout_level=level, atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        )
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"Gap {gap_pct:+.1f}% {side.value}, RVOL={rvol:.1f}",
            meta={"gap_pct": gap_pct, "atr": atr_val},
        )
