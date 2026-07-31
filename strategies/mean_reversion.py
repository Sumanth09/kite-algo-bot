"""Large-cap mean reversion (Connors-style RSI-2 with a trend filter).

Why high-probability: liquid large-caps are noisy but mean-reverting on short
horizons. Buying short-term oversold (RSI-2 < 10) *only when the longer trend is
up* stacks a statistical edge with the primary trend, avoiding the classic
"catching a falling knife" failure.

Regime: pullback within an established trend. Instruments: index heavyweights.
Timeframe: 5-15 min (or daily). Avoid: counter-trend, news-driven crashes.
"""
from __future__ import annotations

from typing import Optional

from analytics import indicators as ind
from strategies.base import Strategy, StrategyContext
from strategies.features import build_common_features
from utils.helpers import round_to_tick
from utils.types import Side, Signal


class MeanReversion(Strategy):
    name = "mean_reversion"
    regime = "trend_pullback"
    min_bars = 60

    def generate_signal(self, ctx: StrategyContext) -> Optional[Signal]:
        rsi_period = int(self._p("rsi_period", 2))
        rsi_buy = float(self._p("rsi_buy", 10))
        rsi_sell = float(self._p("rsi_sell", 90))
        trend_sma = int(self._p("trend_sma", 200))
        atr_mult = float(self._p("atr_stop_mult", 1.5))
        target_rr = float(self._p("target_rr", 1.5))

        df = ctx.df
        if len(df) < max(trend_sma, 60):
            return None
        sma = ind.sma(df["close"], trend_sma).iloc[-1]
        rsi = ind.rsi(df["close"], rsi_period).iloc[-1]
        atr_val = ind.atr(df, 14).iloc[-1]
        price = ctx.price
        if atr_val <= 0 or price != price:  # NaN guard
            return None

        side = None
        if price > sma and rsi < rsi_buy:            # oversold dip in uptrend
            side = Side.BUY
            stop = round_to_tick(price - atr_mult * atr_val)
        elif price < sma and rsi > rsi_sell:         # overbought pop in downtrend
            side = Side.SELL
            stop = round_to_tick(price + atr_mult * atr_val)
        if side is None:
            return None

        risk = abs(price - stop)
        if risk <= 0:
            return None
        target = round_to_tick(price + side.sign * risk * target_rr)
        feats = build_common_features(
            df, side, ctx.now, ctx.index_frame("NIFTY 50"),
            atr_val=atr_val, rr=target_rr, target_rr=target_rr,
        )
        # Reversion trades intentionally lean *against* short-term momentum.
        feats["trend_alignment"] = 0.7  # aligned with the longer SMA trend
        return Signal(
            symbol=ctx.symbol, side=side, strategy=self.name,
            entry_price=round_to_tick(price), stop_loss=stop, target=target,
            timestamp=ctx.now, features=feats,
            reason=f"MR {side.value} RSI{rsi_period}={rsi:.0f} vs SMA{trend_sma}",
            meta={"rsi": rsi, "sma": sma, "atr": atr_val},
        )
