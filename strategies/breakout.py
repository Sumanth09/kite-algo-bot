"""N-bar breakout with liquidity + volume confirmation (Donchian-style).

Why high-probability: a clean break of a well-defined N-bar high on above-average
volume, in a liquid instrument, marks a genuine supply/demand shift. Requiring
both a volume surge and adequate turnover filters false breaks and slippage
traps — the two things that make naive breakout systems bleed.

Regime: range-to-trend transition. Instruments: liquid large-caps. Timeframe:
5-15 min. Avoid: thin names, low RVOL, breaks into the close.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features, liquidity_quality
from utils.helpers import round_to_tick
from utils.types import Side, Signal


class LiquidityBreakout(Strategy):
    name = "breakout"
    regime = "range_to_trend"
    min_bars = 30

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        lookback = int(self._p("lookback", 20))
        min_rvol = float(self._p("min_rvol", 1.8))
        atr_mult = float(self._p("atr_stop_mult", 1.2))
        target_rr = float(self._p("target_rr", 2.0))
        max_extension_atr = float(self._p("max_extension_atr", 0.35))

        df = ctx.df
        if len(df) < lookback + 2:
            return None
        window = df.iloc[-(lookback + 1):-1]  # exclude the current bar
        hi, lo = window["high"].max(), window["low"].min()
        atr_val = ind.atr(df, 14).iloc[-1]
        rvol = ind.relative_volume(df["volume"], 20).iloc[-1]
        if atr_val <= 0 or rvol < min_rvol:
            return None
        if liquidity_quality(df) < 0.3:  # skip illiquid names
            return None

        price = ctx.price
        side = None
        if price > hi:
            # Do not chase a breakout after price has already stretched too far
            # above the prior range. Wait for a fresh setup/retest instead.
            if price - hi > max_extension_atr * atr_val:
                return None
            side = Side.BUY
            stop = round_to_tick(max(hi - atr_mult * atr_val, price - 2 * atr_mult * atr_val))
        elif price < lo:
            side = Side.SELL
            stop = round_to_tick(min(lo + atr_mult * atr_val, price + 2 * atr_mult * atr_val))
        if side is None:
            return None

        if side is Side.BUY and ctx.meta.get("paper_mode", False):
            from strategies.quality import long_entry_quality
            ok, _, _ = long_entry_quality(df, ctx.index_frame("NIFTY 50"), price, hi, atr_val, pullback=False)
            if not ok:
                return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        level = hi if side is Side.BUY else lo
        feats = build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            breakout_level=level, atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        )
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"{lookback}-bar breakout {side.value} of {level:.2f}, RVOL={rvol:.1f}",
            meta={"level": level, "atr": atr_val, "rvol": rvol},
        )
