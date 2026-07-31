"""Weighted signal-quality scoring engine.

Combines the 0..1 features a strategy attaches to its Signal into a single
0..100 conviction score using configurable weights. A trade is only allowed to
proceed if the score clears ``min_score_to_trade`` AND the risk:reward minimum
is met. The per-feature contributions are returned for full explainability —
every trade in the journal can show *why* it scored what it did.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

from utils.logger import get_logger
from utils.types import Signal

logger = get_logger("scoring")

# Default weights; overridden by config.scoring.weights. Must be the same keys
# the feature builder produces.
DEFAULT_WEIGHTS: Dict[str, float] = {
    "trend_alignment": 0.18,
    "volume_confirmation": 0.14,
    "vwap_alignment": 0.12,
    "index_confirmation": 0.12,
    "breakout_quality": 0.12,
    "candle_quality": 0.08,
    "time_of_day": 0.06,
    "volatility_regime": 0.08,
    "liquidity_quality": 0.05,
    "risk_reward": 0.05,
}


@dataclass
class ScoreResult:
    score: float
    contributions: Dict[str, float]
    passed: bool
    reason: str


class SignalScorer:
    def __init__(self, weights: Dict[str, float] | None = None,
                 min_score: float = 65.0, min_rr: float = 1.5):
        self.weights = self._normalise(weights or DEFAULT_WEIGHTS)
        self.min_score = min_score
        self.min_rr = min_rr

    @staticmethod
    def _normalise(weights: Dict[str, float]) -> Dict[str, float]:
        total = sum(weights.values())
        if total <= 0:
            return dict(DEFAULT_WEIGHTS)
        return {k: v / total for k, v in weights.items()}

    def score(self, signal: Signal) -> ScoreResult:
        contributions: Dict[str, float] = {}
        raw = 0.0
        for feat, weight in self.weights.items():
            value = float(signal.features.get(feat, 0.5))  # neutral if missing
            value = max(0.0, min(1.0, value))
            contrib = value * weight * 100.0
            contributions[feat] = round(contrib, 2)
            raw += contrib

        score = round(raw, 2)
        signal.score = score

        if signal.risk_reward < self.min_rr:
            return ScoreResult(score, contributions, False,
                               f"R:R {signal.risk_reward:.2f} < {self.min_rr}")
        if score < self.min_score:
            return ScoreResult(score, contributions, False,
                               f"score {score:.1f} < {self.min_score}")
        return ScoreResult(score, contributions, True, "passed")
