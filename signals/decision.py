"""Composite decision engine — the final trade/no-trade verdict.

Combines the six sub-scores into ``final_signal_score`` and returns a fully
explained ``StrategyDecision``:

    final = Σ weightᵢ · scoreᵢ   over {technical, event, intermarket,
                                       liquidity, regime, risk}

On top of the weighted score there are **hard gates** (any one blocks the
trade), which is how the master safety rule ("skip and log the reason") is
enforced for the new intelligence layer:

  * technical signal failed its own R:R / score check
  * event blackout veto (and strategy isn't event-driven)
  * strongly contradictory intermarket context
  * event-risk level too high (configurable)
  * final score below ``min_final_score``

The event/intermarket *scores* only feed the weighted blend when the strategy
has that enhancement switched on; the *safety vetoes* always apply when the
modules are enabled, so no strategy can trade blind into a known event.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from signals.scoring import ScoreResult
from utils.helpers import clamp
from utils.logger import get_logger
from utils.types import Side, Signal, StrategyDecision, SubScores

logger = get_logger("decision")

DEFAULT_WEIGHTS: Dict[str, float] = {
    "technical": 0.40,
    "event": 0.15,
    "intermarket": 0.15,
    "liquidity": 0.10,
    "regime": 0.12,
    "risk": 0.08,
}


@dataclass
class DecisionConfig:
    weights: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    min_final_score: float = 60.0
    block_on_event_blackout: bool = True
    block_on_contradictory_intermarket: bool = True
    block_event_risk_level: str = "high"   # skip fresh entries when >= this level
    event_risk_block_enabled: bool = True


class DecisionEngine:
    def __init__(self, config: Optional[DecisionConfig] = None):
        self.cfg = config or DecisionConfig()
        self.weights = self._normalise(self.cfg.weights)

    @staticmethod
    def _normalise(weights: Dict[str, float]) -> Dict[str, float]:
        total = sum(weights.values())
        return {k: v / total for k, v in weights.items()} if total > 0 else dict(DEFAULT_WEIGHTS)

    # ------------------------------------------------------------------
    def decide(
        self,
        signal: Signal,
        technical: ScoreResult,
        event_result,
        intermarket_result,
        market_context,
        *,
        use_events: bool = True,
        use_intermarket: bool = True,
    ) -> StrategyDecision:
        """Combine everything into a StrategyDecision (never raises)."""
        scores = SubScores()
        reasons: List[str] = []

        # --- Technical (always the anchor) ---
        scores.technical = technical.score
        scores.liquidity = clamp(float(signal.features.get("liquidity_quality", 0.5)) * 100.0, 0, 100)

        # --- Event ---
        if event_result is not None:
            scores.event = event_result.score if use_events else 50.0
        # --- Intermarket ---
        if intermarket_result is not None:
            scores.intermarket = intermarket_result.score if use_intermarket else 50.0
        # --- Regime + risk from context ---
        if market_context is not None:
            scores.regime = market_context.regime_score(signal.side, signal.symbol)
            scores.risk = self._risk_score(market_context)

        final = sum(self.weights[k] * getattr(scores, k) for k in self.weights)
        final = round(clamp(final, 0.0, 100.0), 2)

        # ---------------- hard gates ----------------
        if not technical.passed:
            reasons.append(f"technical: {technical.reason}")

        if event_result is not None and self.cfg.block_on_event_blackout and event_result.veto:
            reasons.extend(event_result.reasons[:2])

        if (intermarket_result is not None and use_intermarket
                and self.cfg.block_on_contradictory_intermarket
                and intermarket_result.contradictory):
            reasons.append(intermarket_result.reasons[0] if intermarket_result.reasons
                           else "contradictory intermarket context")

        if (market_context is not None and self.cfg.event_risk_block_enabled
                and self._risk_rank(market_context.event_risk_level)
                >= self._risk_rank(self.cfg.block_event_risk_level)):
            reasons.append(f"event risk {market_context.event_risk_level}")

        if final < self.cfg.min_final_score:
            reasons.append(f"final score {final:.1f} < {self.cfg.min_final_score}")

        decision = StrategyDecision(
            strategy_name=signal.strategy,
            symbol=signal.symbol,
            base_signal=signal.side,
            scores=scores,
            final_signal_score=final,
            trade_allowed=len(reasons) == 0,
            rejection_reasons=reasons,
            signal=signal,
        )
        if market_context is not None:
            decision.notes["context"] = market_context.to_log()
        if event_result is not None:
            decision.notes["event_reasons"] = event_result.reasons[:3]
        if intermarket_result is not None:
            decision.notes["intermarket"] = intermarket_result.drivers
        signal.score = final  # downstream sizing/journal use the composite score
        return decision

    # ------------------------------------------------------------------
    @staticmethod
    def _risk_score(context) -> float:
        """Map event-risk + regime health to a 0..100 'safety' score."""
        base = {"low": 80.0, "elevated": 55.0, "high": 30.0}.get(context.event_risk_level, 60.0)
        if context.market_regime == "volatile":
            base -= 15.0
        return round(clamp(base, 0.0, 100.0), 2)

    @staticmethod
    def _risk_rank(level: str) -> int:
        return {"low": 0, "elevated": 1, "high": 2}.get(level, 0)
