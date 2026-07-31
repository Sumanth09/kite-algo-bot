"""Scoring engine tests."""
from __future__ import annotations

from datetime import datetime

from signals.scoring import SignalScorer
from utils.types import Side, Signal


def _sig(features, entry=100, stop=99, target=103):
    s = Signal(symbol="X", side=Side.BUY, strategy="u", entry_price=entry,
               stop_loss=stop, target=target, timestamp=datetime.now())
    s.features = features
    return s


def test_perfect_features_score_high():
    scorer = SignalScorer(min_score=65, min_rr=1.5)
    feats = {k: 1.0 for k in scorer.weights}
    res = scorer.score(_sig(feats))
    assert res.score > 95 and res.passed


def test_poor_features_fail_threshold():
    scorer = SignalScorer(min_score=65, min_rr=1.5)
    feats = {k: 0.2 for k in scorer.weights}
    res = scorer.score(_sig(feats))
    assert not res.passed and "score" in res.reason


def test_low_rr_fails_even_with_good_score():
    scorer = SignalScorer(min_score=10, min_rr=2.0)
    feats = {k: 1.0 for k in scorer.weights}
    res = scorer.score(_sig(feats, entry=100, stop=99, target=101))  # RR=1
    assert not res.passed and "R:R" in res.reason


def test_contributions_sum_matches_score():
    scorer = SignalScorer()
    feats = {k: 0.5 for k in scorer.weights}
    res = scorer.score(_sig(feats))
    assert abs(sum(res.contributions.values()) - res.score) < 0.5


def test_missing_feature_defaults_neutral():
    scorer = SignalScorer(min_score=0)
    res = scorer.score(_sig({}))  # all missing -> ~50
    assert 45 <= res.score <= 55
