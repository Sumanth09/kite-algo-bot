"""Strategy registry.

Maps config keys to strategy classes and builds the enabled set from config.
"""
from __future__ import annotations

from typing import Dict, List, Type

from strategies.atr_trend import AtrTrendContinuation
from strategies.base import Strategy, StrategyContext  # noqa: F401
from strategies.breakout import LiquidityBreakout
from strategies.gap_and_go import GapAndGo
from strategies.index_trend import IndexTrendFollowing
from strategies.mean_reversion import MeanReversion
from strategies.orb import OpeningRangeBreakout
from strategies.swing import SwingBreakout, SwingMomentum, SwingPullback
from strategies.vwap_pullback import VwapPullback

STRATEGY_REGISTRY: Dict[str, Type[Strategy]] = {
    # Intraday
    OpeningRangeBreakout.name: OpeningRangeBreakout,
    VwapPullback.name: VwapPullback,
    IndexTrendFollowing.name: IndexTrendFollowing,
    GapAndGo.name: GapAndGo,
    MeanReversion.name: MeanReversion,
    AtrTrendContinuation.name: AtrTrendContinuation,
    LiquidityBreakout.name: LiquidityBreakout,
    # Swing
    SwingPullback.name: SwingPullback,
    SwingBreakout.name: SwingBreakout,
    SwingMomentum.name: SwingMomentum,
}


def build_strategies(strategy_cfg: Dict[str, dict], style: str = "intraday") -> List[Strategy]:
    """Instantiate the enabled strategies valid for the active trading ``style``.

    A strategy runs only if it is enabled in config AND its ``styles`` includes
    the active style, so switching intraday<->swing swaps the strategy set.
    """
    active: List[Strategy] = []
    for key, cfg in strategy_cfg.items():
        if not cfg.get("enabled", False):
            continue
        cls = STRATEGY_REGISTRY.get(key)
        if cls is None:
            continue
        if style not in cls.styles:
            continue
        active.append(cls(params=cfg.get("params", {})))
    return active
