"""Live portfolio monitor: rolling snapshot of equity, exposure and open risk.

The engine calls ``snapshot`` each cycle; the result feeds alerts and the
end-of-day summary. Kept separate from RiskManager (which *decides*) — this only
*observes and reports*.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from utils.types import Position


@dataclass
class PortfolioSnapshot:
    equity: float
    cash: float
    open_positions: int
    gross_exposure: float
    unrealized_pnl: float
    realized_pnl: float
    open_risk: float           # sum of (entry-stop)*qty still at risk


class PortfolioMonitor:
    def __init__(self, starting_capital: float):
        self.starting_capital = starting_capital

    def snapshot(
        self,
        positions: List[Position],
        prices: Dict[str, float],
        realized_pnl: float,
    ) -> PortfolioSnapshot:
        unreal = 0.0
        gross = 0.0
        open_risk = 0.0
        for p in positions:
            px = prices.get(p.symbol, p.current_price)
            unreal += p.unrealized_pnl(px)
            gross += p.quantity * px
            open_risk += abs(p.entry_price - p.effective_stop) * p.quantity
        equity = self.starting_capital + realized_pnl + unreal
        return PortfolioSnapshot(
            equity=round(equity, 2),
            cash=round(equity - gross, 2),
            open_positions=len(positions),
            gross_exposure=round(gross, 2),
            unrealized_pnl=round(unreal, 2),
            realized_pnl=round(realized_pnl, 2),
            open_risk=round(open_risk, 2),
        )
