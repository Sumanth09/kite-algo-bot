"""Performance reporting: metrics, equity curve, strategy breakdown.

Consumes a list of ``Trade`` objects and produces the standard stat pack
(win rate, profit factor, expectancy, max drawdown, etc.) plus a per-strategy
table and an equity-curve CSV.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List

from utils.logger import get_logger
from utils.types import Trade

logger = get_logger("reporter")

_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"


@dataclass
class PerfMetrics:
    trades: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    gross_profit: float = 0.0
    gross_loss: float = 0.0
    net_pnl: float = 0.0
    total_charges: float = 0.0
    profit_factor: float = 0.0
    expectancy: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    max_drawdown: float = 0.0
    max_drawdown_pct: float = 0.0
    equity_curve: List[float] = field(default_factory=list)

    def as_dict(self) -> Dict:
        d = self.__dict__.copy()
        d.pop("equity_curve", None)
        return {k: round(v, 3) if isinstance(v, float) else v for k, v in d.items()}


def compute_metrics(trades: List[Trade], starting_equity: float = 0.0) -> PerfMetrics:
    m = PerfMetrics()
    m.trades = len(trades)
    if not trades:
        return m

    equity = starting_equity
    peak = starting_equity
    max_dd = 0.0
    curve = [starting_equity]

    for t in sorted(trades, key=lambda x: x.exit_time):
        net = t.net_pnl
        m.net_pnl += net
        m.total_charges += t.charges
        if net >= 0:
            m.wins += 1
            m.gross_profit += net
        else:
            m.losses += 1
            m.gross_loss += -net
        equity += net
        curve.append(equity)
        peak = max(peak, equity)
        dd = peak - equity
        max_dd = max(max_dd, dd)

    m.win_rate = m.wins / m.trades * 100.0
    m.avg_win = m.gross_profit / m.wins if m.wins else 0.0
    m.avg_loss = m.gross_loss / m.losses if m.losses else 0.0
    m.profit_factor = (m.gross_profit / m.gross_loss) if m.gross_loss > 0 else float("inf")
    win_p = m.wins / m.trades
    m.expectancy = win_p * m.avg_win - (1 - win_p) * m.avg_loss
    m.max_drawdown = max_dd
    m.max_drawdown_pct = (max_dd / peak * 100.0) if peak > 0 else 0.0
    m.equity_curve = curve
    return m


def by_strategy(trades: List[Trade]) -> Dict[str, PerfMetrics]:
    buckets: Dict[str, List[Trade]] = {}
    for t in trades:
        buckets.setdefault(t.strategy, []).append(t)
    return {name: compute_metrics(ts) for name, ts in buckets.items()}


def write_equity_curve(metrics: PerfMetrics, run_id: str) -> Path:
    _LOG_DIR.mkdir(exist_ok=True)
    path = _LOG_DIR / f"equity_{run_id}.csv"
    with path.open("w") as fh:
        fh.write("step,equity\n")
        for i, eq in enumerate(metrics.equity_curve):
            fh.write(f"{i},{eq:.2f}\n")
    return path


def print_report(metrics: PerfMetrics, strat_metrics: Dict[str, PerfMetrics] | None = None) -> None:
    print("\n================ PERFORMANCE REPORT ================")
    d = metrics.as_dict()
    for key in ["trades", "win_rate", "net_pnl", "profit_factor", "expectancy",
                "avg_win", "avg_loss", "max_drawdown", "max_drawdown_pct", "total_charges"]:
        print(f"  {key:<18}: {d.get(key)}")
    if strat_metrics:
        print("\n  --- By strategy ---")
        print(f"  {'strategy':<16}{'trades':>7}{'win%':>8}{'net_pnl':>12}{'PF':>8}")
        for name, sm in strat_metrics.items():
            pf = sm.profit_factor if sm.profit_factor != float("inf") else 999.0
            print(f"  {name:<16}{sm.trades:>7}{sm.win_rate:>8.1f}{sm.net_pnl:>12.1f}{pf:>8.2f}")
    print("===================================================\n")
