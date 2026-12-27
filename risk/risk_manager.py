"""Risk manager: position sizing + every pre-trade gate + kill switches.

This is the single authority that can veto a trade. The execution engine must
call ``evaluate`` and only proceed if the returned ``RiskDecision.approved`` is
True. Sizing is always derived from stop distance and account risk — never from
a fixed lot count — so a wider stop automatically means a smaller position.

Active protections:
  * per-trade risk cap (% of capital)
  * daily loss limit
  * peak-to-trough drawdown kill switch
  * max open positions / max capital deployed
  * per-theme (sector/index) exposure cap
  * consecutive-loss circuit breaker
  * expiry-day caution (tightened sizing)
  * no averaging down / no duplicate symbol
  * broker/API health kill switch
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
import os
from typing import Dict, List, Optional

from config.settings import AppConfig
from utils.helpers import floor_to_lot
from utils.logger import get_logger
from utils.market_calendar import is_expiry_day
from utils.types import Position, Signal

logger = get_logger("risk")


# Coarse theme map so we can cap correlated exposure. Extend as needed.
THEME_MAP = {
    "HDFCBANK": "banks", "ICICIBANK": "banks", "SBIN": "banks",
    "AXISBANK": "banks", "KOTAKBANK": "banks", "NIFTY BANK": "banks",
    "INFY": "it", "TCS": "it", "WIPRO": "it", "HCLTECH": "it",
    "RELIANCE": "energy", "ONGC": "energy",
    "NIFTY 50": "index",
}


@dataclass
class RiskDecision:
    approved: bool
    quantity: int = 0
    reason: str = ""
    risk_amount: float = 0.0


@dataclass
class RiskState:
    """Mutable daily/rolling risk accounting."""

    day: date
    starting_capital: float
    realized_pnl: float = 0.0
    peak_equity: float = 0.0
    consecutive_losses: int = 0
    trades_today: int = 0
    halted: bool = False
    halt_reason: str = ""

    def equity(self, open_pnl: float = 0.0) -> float:
        return self.starting_capital + self.realized_pnl + open_pnl


class RiskManager:
    def __init__(self, config: AppConfig):
        self.cfg = config
        self.rk = config.risk
        self.state = RiskState(
            day=date.today(),
            starting_capital=config.capital,
            peak_equity=config.capital,
        )

    # ------------------------------------------------------------------
    # Daily lifecycle
    # ------------------------------------------------------------------
    def start_new_day(self, capital: float, when: Optional[date] = None) -> None:
        self.state = RiskState(
            day=when or date.today(),
            starting_capital=capital,
            peak_equity=capital,
        )
        logger.info("Risk day reset. Capital=%.2f", capital)

    # ------------------------------------------------------------------
    # Kill switches
    # ------------------------------------------------------------------
    def check_kill_switches(self, open_pnl: float, api_healthy: bool) -> Optional[str]:
        """Return a halt reason if any global stop is breached, else None."""
        if self.state.halted:
            return self.state.halt_reason

        if not api_healthy:
            return self._halt("Broker/API health check failed")

        equity = self.state.equity(open_pnl)
        self.state.peak_equity = max(self.state.peak_equity, equity)

        daily_loss_pct = -(self.state.realized_pnl + open_pnl) / self.state.starting_capital * 100.0
        if daily_loss_pct >= self.rk.max_daily_loss_pct:
            return self._halt(f"Daily loss {daily_loss_pct:.2f}% >= {self.rk.max_daily_loss_pct}%")

        dd_pct = (self.state.peak_equity - equity) / self.state.peak_equity * 100.0
        if dd_pct >= self.rk.max_drawdown_pct:
            return self._halt(f"Drawdown {dd_pct:.2f}% >= {self.rk.max_drawdown_pct}%")

        # One-day operator override: bypass only the consecutive-loss breaker.
        # Daily-loss, drawdown and broker/API protections remain active.
        ignore_consecutive_loss_date = os.getenv("PAPER_IGNORE_CONSECUTIVE_LOSS_KILL_SWITCH_DATE", "").strip()
        if (self.state.consecutive_losses >= self.rk.max_consecutive_losses
                and ignore_consecutive_loss_date != date.today().isoformat()):
            return self._halt(
                f"Consecutive losses {self.state.consecutive_losses} "
                f">= {self.rk.max_consecutive_losses}"
            )
        return None

    def _halt(self, reason: str) -> str:
        if not self.state.halted:
            logger.error("KILL SWITCH: %s", reason)
        self.state.halted = True
        self.state.halt_reason = reason
        return reason

    # ------------------------------------------------------------------
    # Per-trade evaluation
    # ------------------------------------------------------------------
    def evaluate(
        self,
        signal: Signal,
        open_positions: List[Position],
        available_margin: float,
        lot_size: int = 1,
        now: Optional[datetime] = None,
    ) -> RiskDecision:
        """Run every pre-trade gate and size the position. Fail-closed."""
        now = now or datetime.now()

        if self.state.halted:
            return RiskDecision(False, reason=f"halted: {self.state.halt_reason}")

        # --- structural gates ---
        if signal.side.value == "BUY" and not (signal.stop_loss < signal.entry_price < signal.target):
            return RiskDecision(False, reason="invalid BUY geometry: stop_loss < entry_price < target required")
        if signal.side.value == "SELL" and not (signal.target < signal.entry_price < signal.stop_loss):
            return RiskDecision(False, reason="invalid SELL geometry: target < entry_price < stop_loss required")
        if len(open_positions) >= self.rk.max_open_positions:
            return RiskDecision(False, reason="max open positions reached")

        if self.rk.no_averaging_down and any(p.symbol == signal.symbol for p in open_positions):
            return RiskDecision(False, reason=f"already in {signal.symbol} (no averaging)")

        if signal.risk_reward < self.rk.min_risk_reward:
            return RiskDecision(False, reason=f"R:R {signal.risk_reward:.2f} below min")

        risk_per_unit = signal.risk_per_unit
        if risk_per_unit <= 0:
            return RiskDecision(False, reason="invalid stop (zero risk)")

        # --- risk budget & sizing ---
        risk_budget = self.state.starting_capital * self.rk.max_risk_per_trade_pct / 100.0
        # Expiry-day caution: halve risk on weekly/monthly expiry.
        if self.cfg.session.expiry_day_caution and is_expiry_day(now.date()):
            risk_budget *= 0.5

        raw_qty = int(risk_budget / risk_per_unit)
        qty = floor_to_lot(raw_qty, lot_size)
        if qty <= 0:
            return RiskDecision(False, reason="position size rounds to zero")

        notional = qty * signal.entry_price

        # --- margin / capital-deployed gates ---
        if notional > available_margin:
            # Shrink to fit available margin, keep whole lots.
            qty = floor_to_lot(int(available_margin / signal.entry_price), lot_size)
            if qty <= 0:
                return RiskDecision(False, reason="insufficient margin")
            notional = qty * signal.entry_price

        deployed = sum(p.quantity * p.entry_price for p in open_positions)
        max_deploy = self.state.starting_capital * self.rk.max_capital_deployed_pct / 100.0
        deployment_room = max(0.0, max_deploy - deployed)
        qty = min(qty, floor_to_lot(int(deployment_room / signal.entry_price), lot_size))
        if qty <= 0:
            return RiskDecision(False, reason="capital deployment cap reached")

        # Unmapped symbols are not one artificial sector; global limits still apply.
        theme = THEME_MAP.get(signal.symbol, "other")
        if theme != "other":
            theme_exposure = sum(p.quantity * p.entry_price for p in open_positions
                                 if THEME_MAP.get(p.symbol, "other") == theme)
            max_theme = self.state.starting_capital * self.rk.max_exposure_per_theme_pct / 100.0
            theme_room = max(0.0, max_theme - theme_exposure)
            qty = min(qty, floor_to_lot(int(theme_room / signal.entry_price), lot_size))
            if qty <= 0:
                return RiskDecision(False, reason=f"theme '{theme}' exposure cap reached")
        notional = qty * signal.entry_price

        return RiskDecision(
            approved=True,
            quantity=qty,
            reason="approved",
            risk_amount=qty * risk_per_unit,
        )

    # ------------------------------------------------------------------
    # Outcome bookkeeping
    # ------------------------------------------------------------------
    def record_fill(self) -> None:
        self.state.trades_today += 1

    def record_trade_result(self, net_pnl: float) -> None:
        """Update realized P&L and the consecutive-loss counter."""
        self.state.realized_pnl += net_pnl
        if net_pnl < 0:
            self.state.consecutive_losses += 1
        else:
            self.state.consecutive_losses = 0
        logger.info(
            "Trade closed pnl=%.2f | day_realized=%.2f | consec_losses=%d",
            net_pnl, self.state.realized_pnl, self.state.consecutive_losses,
        )

    def can_open_new(self, now: datetime) -> bool:
        """Session-time gate for opening fresh trades.

        For swing (non-intraday) the intraday cut-off is irrelevant — entries are
        allowed whenever a daily bar qualifies.
        """
        if self.state.halted:
            return False
        if not self.cfg.intraday:
            return True
        cutoff = "13:30" if getattr(self.cfg.mode, "value", self.cfg.mode) == "paper" else self.cfg.session.no_new_trades_after
        hh, mm = (int(x) for x in cutoff.split(":"))
        return now.time() < datetime(now.year, now.month, now.day, hh, mm).time()
