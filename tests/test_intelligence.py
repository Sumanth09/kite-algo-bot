"""Tests for the event + intermarket + decision intelligence layer."""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from intelligence.events.classifier import classify_phase, enrich, infer_sentiment
from intelligence.events.engine import EventIntelligence
from intelligence.events.schema import EventPhase, EventType, MarketEvent
from intelligence.events.scoring import EventScorer
from intelligence.events.store import EventStore
from intelligence.intermarket.analyzer import IntermarketAnalyzer
from intelligence.intermarket.connectors import FrameIntermarketSource
from intelligence.context import MarketContext
from signals.decision import DecisionConfig, DecisionEngine
from signals.scoring import SignalScorer
from utils.types import Side, Signal


# ----------------------------- helpers -----------------------------
def _event(symbol="HDFCBANK", et=EventType.FINANCIAL_RESULTS, minutes_ahead=60,
           severity=85.0, relevance=85.0, sentiment=0.0):
    return MarketEvent(
        event_id=f"t-{symbol}-{minutes_ahead}", source="test", company_name=symbol,
        symbol=symbol, sector="banks", event_type=et,
        headline="Q results: PAT beats estimates",
        event_time=datetime(2024, 1, 2, 10, 0) + timedelta(minutes=minutes_ahead),
        severity_score=severity, relevance_score=relevance, sentiment_bias=sentiment,
    )


def _signal(symbol="HDFCBANK", side=Side.BUY):
    s = Signal(symbol=symbol, side=side, strategy="orb", entry_price=100,
               stop_loss=99, target=103, timestamp=datetime(2024, 1, 2, 10, 0))
    s.features = {"liquidity_quality": 0.9}
    return s


def _driver_frame(direction: float, n=80, base=100.0):
    idx = pd.date_range("2024-01-01 09:15", periods=n, freq="1min")
    close = base * (1 + np.linspace(0, direction, n))
    return pd.DataFrame({"open": close, "high": close * 1.001,
                         "low": close * 0.999, "close": close,
                         "volume": np.full(n, 1000.0)}, index=idx)


# ----------------------------- schema / classifier -----------------------------
def test_sentiment_lexicon():
    assert infer_sentiment("Company beats estimates, record profit") > 0
    assert infer_sentiment("Firm misses, warning of loss") < 0
    assert infer_sentiment("Board to meet") == 0


def test_enrich_sets_severity_and_relevance():
    ev = MarketEvent("x", "s", "HDFCBANK", "HDFCBANK", "banks",
                     EventType.FINANCIAL_RESULTS, "PAT beats estimates",
                     datetime(2024, 1, 2, 10, 0))
    enrich(ev, ["HDFCBANK"])
    assert ev.severity_score >= 80 and ev.relevance_score == 85.0
    assert ev.sentiment_bias > 0  # "beats" -> positive


def test_classify_phase():
    now = datetime(2024, 1, 2, 10, 0)
    assert classify_phase(_event(minutes_ahead=120), now) is EventPhase.PRE
    assert classify_phase(_event(minutes_ahead=-10, et=EventType.EARNINGS_CALL), now) is EventPhase.LIVE
    assert classify_phase(_event(minutes_ahead=-600), now) is EventPhase.POST


# ----------------------------- store + engine -----------------------------
def test_store_window_and_event_risk():
    store = EventStore(persist=False)
    store.add(_event(minutes_ahead=30))
    intel = EventIntelligence(store=store, universe=["HDFCBANK"])
    now = datetime(2024, 1, 2, 10, 0)
    active = intel.get_active_events("HDFCBANK", now)
    assert len(active) == 1
    assert intel.event_risk("HDFCBANK", now) > 50  # imminent high-severity


# ----------------------------- event scoring -----------------------------
def test_blackout_vetoes_non_event_driven_strategy():
    scorer = EventScorer(event_driven_strategies=["gap_and_go"])
    now = datetime(2024, 1, 2, 10, 0)
    events = [_event(minutes_ahead=30)]  # results in 30 min -> blackout
    res = scorer.score(Side.BUY, "orb", events, now)
    assert res.blackout and res.veto


def test_event_driven_strategy_exempt_from_blackout():
    scorer = EventScorer(event_driven_strategies=["gap_and_go"])
    now = datetime(2024, 1, 2, 10, 0)
    res = scorer.score(Side.BUY, "gap_and_go", [_event(minutes_ahead=30)], now)
    assert res.blackout and not res.veto  # flagged but not vetoed


def test_positive_event_boosts_aligned_long():
    scorer = EventScorer(severity_floor=200)  # disable blackout to isolate boost
    now = datetime(2024, 1, 2, 10, 0)
    ev = _event(minutes_ahead=30, sentiment=0.9)
    res = scorer.score(Side.BUY, "orb", [ev], now)
    assert res.score > 55 and res.aligned_bias > 0


def test_positive_event_penalises_opposing_short():
    scorer = EventScorer(severity_floor=200)
    now = datetime(2024, 1, 2, 10, 0)
    ev = _event(minutes_ahead=30, sentiment=0.9)
    res = scorer.score(Side.SELL, "orb", [ev], now)
    assert res.score < 45 and res.aligned_bias < 0


# ----------------------------- intermarket -----------------------------
def test_intermarket_confirms_and_contradicts():
    # Strong up-trending drivers should confirm a long and contradict a short.
    frames = {
        "NIFTY 50": _driver_frame(0.05), "NIFTY BANK": _driver_frame(0.05),
        "INDIAVIX": _driver_frame(-0.05, base=14),
    }
    analyzer = IntermarketAnalyzer(FrameIntermarketSource(frames), lookback=60)
    long_res = analyzer.analyze("HDFCBANK", Side.BUY)
    short_res = analyzer.analyze("HDFCBANK", Side.SELL)
    assert long_res.score > 55
    assert short_res.score < 45
    assert short_res.contradictory  # strongly opposed -> veto candidate


# ----------------------------- decision engine -----------------------------
def _ctx(regime="bullish_trend", event_risk="low"):
    return MarketContext(now=datetime(2024, 1, 2, 10, 0), market_regime=regime,
                         event_risk_level=event_risk, cross_asset_value=0.3,
                         cross_asset_bias="positive")


def test_decision_blocks_on_event_veto():
    engine = DecisionEngine(DecisionConfig(min_final_score=0))
    sig = _signal()
    tech = SignalScorer(min_score=0).score(sig)

    class _Ev:  # minimal event-result stand-in
        score, blackout, veto, aligned_bias, reasons = 85.0, True, True, 0.0, ["event blackout veto"]

    d = engine.decide(sig, tech, _Ev(), None, _ctx(),
                      use_events=True, use_intermarket=True)
    assert not d.trade_allowed and any("blackout" in r for r in d.rejection_reasons)


def test_decision_blocks_on_contradictory_intermarket():
    engine = DecisionEngine(DecisionConfig(min_final_score=0))
    sig = _signal()
    tech = SignalScorer(min_score=0).score(sig)

    class _Xm:
        score, contradictory, drivers, reasons = 10.0, True, {}, ["cross-market contradicts BUY"]

    d = engine.decide(sig, tech, None, _Xm(), _ctx(),
                      use_events=False, use_intermarket=True)
    assert not d.trade_allowed


def test_decision_allows_clean_setup_and_reports_scores():
    engine = DecisionEngine(DecisionConfig(min_final_score=55))
    sig = _signal()
    tech = SignalScorer(min_score=0, min_rr=1.0).score(sig)  # passes

    class _Ev:
        score, blackout, veto, aligned_bias, reasons = 80.0, False, False, 0.4, []

    class _Xm:
        score, contradictory, drivers, reasons = 75.0, False, {"NIFTY 50": 0.4}, []

    d = engine.decide(sig, tech, _Ev(), _Xm(), _ctx(),
                      use_events=True, use_intermarket=True)
    assert d.trade_allowed
    assert d.event_score == 80.0 and d.intermarket_score == 75.0
    assert 0 <= d.final_signal_score <= 100
    # output object carries the required fields
    log = d.to_log()
    assert set(["strategy", "base_signal", "final_score", "trade_allowed",
                "scores", "rejection_reasons"]).issubset(log.keys())


def test_high_event_risk_blocks_new_entry():
    engine = DecisionEngine(DecisionConfig(min_final_score=0, block_event_risk_level="high"))
    sig = _signal()
    tech = SignalScorer(min_score=0).score(sig)
    d = engine.decide(sig, tech, None, None, _ctx(event_risk="high"),
                      use_events=True, use_intermarket=True)
    assert not d.trade_allowed and any("event risk" in r for r in d.rejection_reasons)


def test_switch_off_neutralises_scores():
    engine = DecisionEngine(DecisionConfig(min_final_score=0))
    sig = _signal()
    tech = SignalScorer(min_score=0).score(sig)

    class _Ev:
        score, blackout, veto, aligned_bias, reasons = 90.0, False, False, 0.5, []

    d = engine.decide(sig, tech, _Ev(), None, _ctx(),
                      use_events=False, use_intermarket=True)
    assert d.event_score == 50.0  # enhancement switched off -> neutral
