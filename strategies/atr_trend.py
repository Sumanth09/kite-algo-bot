"""ATR trend continuation (Chandelier / Supertrend-style).

Why high-probability: riding an established trend with an ATR-based trailing
stop lets winners run while capping give-back. Entering on a shallow pullback to
the EMA inside an ATR-defined uptrend captures continuation with a stop that
adapts to volatility.

Regime: sustained trend. Instruments: liquid stocks & indices. Timeframe: 5-15
min. Avoid: rangebound/low-ATR tape, exhaustion after extended runs.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features
from utils.helpers import round_to_tick
from utils.types import Side, Signal


class AtrTrendContinuation(Strategy):
    name = "atr_trend"
    regime = "trending"
    min_bars = 40

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        ema_period = int(self._p("ema_period", 20))
        atr_period = int(self._p("atr_period", 14))
        atr_mult = float(self._p("atr_stop_mult", 2.0))
        target_rr = float(self._p("target_rr", 2.5))

        df = ctx.df
        ema = ind.ema(df["close"], ema_period)
        atr_val = ind.atr(df, atr_period).iloc[-1]
        if ema.isna().iloc[-1] or atr_val <= 0:
            return None

        price = ctx.price
        ema_now = ema.iloc[-1]
        ema_slope = ema.iloc[-1] - ema.iloc[-5]
        last, prev = df.iloc[-1], df.iloc[-2]

        side = None
        # Uptrend: rising EMA, price pulled back to EMA then closed back above.
        if ema_slope > 0 and prev["low"] <= ema_now and last["close"] > ema_now:
            side = Side.BUY
            stop = round_to_tick(price - atr_mult * atr_val)
        elif ema_slope < 0 and prev["high"] >= ema_now and last["close"] < ema_now:
            side = Side.SELL
            stop = round_to_tick(price + atr_mult * atr_val)
        if side is None:
            return None

        if side is Side.BUY and ctx.meta.get("paper_mode", False):
            from strategies.quality import long_entry_quality
            ok, _, _ = long_entry_quality(df, ctx.index_frame("NIFTY 50"), price, ema_now, atr_val, pullback=True)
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
            reason=f"ATR trend {side.value}, EMA{ema_period} pullback",
            meta={"atr": atr_val, "ema": ema_now},
        )
