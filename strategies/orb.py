"""Opening Range Breakout (ORB) with volume confirmation.

Why high-probability: the first 15 minutes set the day's initial balance. A
breakout of that range *on expanding volume*, aligned with the index, tends to
continue as trapped counter-traders cover. Volume is the key filter that
separates real breakouts from noise.

Regime: trending / high-volatility open.  Instruments: liquid large-caps.
Timeframe: 1-5 min. Avoid: gap-into-resistance, expiry chop, thin volume.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features
from utils.helpers import round_to_tick
from utils.market_calendar import minutes_since_open
from utils.types import Side, Signal


class OpeningRangeBreakout(Strategy):
    name = "orb"
    regime = "trending_open"
    min_bars = 20

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        or_minutes = int(self._p("opening_range_minutes", 15))
        min_rvol = float(self._p("min_rvol", 1.5))
        atr_mult = float(self._p("atr_stop_mult", 1.0))
        target_rr = float(self._p("target_rr", 2.0))

        since_open = minutes_since_open(ctx.now)
        # Only trade the breakout window: after the range forms, before midday.
        if since_open < or_minutes + 1 or since_open > 150:
            return None

        df = ctx.df
        day = df[df.index.normalize() == df.index[-1].normalize()]
        # Bars that make up the opening range.
        bar_min = self._infer_bar_minutes(day)
        or_bars = max(1, or_minutes // bar_min)
        if len(day) <= or_bars:
            return None
        opening = day.iloc[:or_bars]
        or_high, or_low = opening["high"].max(), opening["low"].min()

        atr_val = ind.atr(df, 14).iloc[-1]
        rvol = ind.relative_volume(df["volume"], 20).iloc[-1]
        price = ctx.price
        if atr_val <= 0 or rvol < min_rvol:
            return None

        side = None
        if price > or_high:
            side = Side.BUY
            stop = round_to_tick(min(or_low, price - atr_mult * atr_val))
        elif price < or_low:
            side = Side.SELL
            stop = round_to_tick(max(or_high, price + atr_mult * atr_val))
        if side is None:
            return None

        if side is Side.BUY and ctx.meta.get("paper_mode", False):
            from strategies.quality import long_entry_quality
            ok, _, _ = long_entry_quality(df, ctx.index_frame("NIFTY 50"), price, or_high, atr_val, pullback=False)
            if not ok:
                return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        level = or_high if side is Side.BUY else or_low

        rr = target_rr
        feats = build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            breakout_level=level, atr_val=atr_val, rr=rr, target_rr=target_rr,
        )
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"ORB {side.value} break of {level:.2f}, RVOL={rvol:.2f}",
            meta={"or_high": or_high, "or_low": or_low, "atr": atr_val},
        )

    @staticmethod
    def _infer_bar_minutes(day) -> int:
        if len(day) < 2:
            return 1
        delta = (day.index[1] - day.index[0]).total_seconds() / 60.0
        return max(1, int(round(delta)))
