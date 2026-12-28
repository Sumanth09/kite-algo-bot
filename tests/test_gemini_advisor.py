import os

from intelligence.gemini_advisor import GeminiAdvisor


def test_advisor_waits_for_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    advisor = GeminiAdvisor()
    assert advisor.submit({"symbol": "TEST", "timestamp": "2026-12-16T10:00:00"}) is False
    assert advisor.status()["configured"] is False
    assert advisor.status()["status"] == "awaiting_api_key"


def test_advisor_status_reports_primary_directional_mode(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    advisor = GeminiAdvisor()
    status = advisor.status()
    assert status["provider"] == "Google Gemini"
    assert status["mode"] == "GEMINI_PRIMARY_DIRECTIONAL_DECISION"
    assert status["configured"] is True


def test_review_returns_matching_async_gemini_result(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr("intelligence.gemini_advisor.HISTORY", tmp_path / "advice.jsonl")
    monkeypatch.setattr("intelligence.gemini_advisor.QUOTA_STATE", tmp_path / "quota.json")
    advisor = GeminiAdvisor()
    advisor._analyse = lambda c: {"symbol": c["symbol"], "strategy": "breakout", "timestamp": c["timestamp"], "verdict": "REJECT", "confidence": 92}
    result = advisor.review({"symbol": "TEST", "timestamp": "2026-12-21T10:00:00"}, timeout=1.0)
    assert result["verdict"] == "REJECT"
    assert result["confidence"] == 92
    assert advisor.status()["completed"] >= 1


def test_advisor_status_exposes_daily_budget_and_timeouts(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MAX_DAILY_CALLS", "45")
    advisor = GeminiAdvisor()
    status = advisor.status()
    assert status["daily_limit"] == 45
    assert status["timeouts"] == 0


def test_zero_daily_limit_means_no_application_cap(monkeypatch):
    monkeypatch.setenv("GEMINI_MAX_DAILY_CALLS", "0")
    advisor = GeminiAdvisor()
    status = advisor.status()
    assert status["daily_limit"] == 0
    assert status["daily_limit_mode"] == "unlimited_application_cap"


def test_positive_daily_limit_remains_enforced(monkeypatch):
    monkeypatch.setenv("GEMINI_MAX_DAILY_CALLS", "7")
    advisor = GeminiAdvisor()
    status = advisor.status()
    assert status["daily_limit"] == 7
    assert status["daily_limit_mode"] == "capped"


def test_outcome_learning_uses_only_exact_candidate_matches(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    advisor = GeminiAdvisor()
    advisor._recent = [
        {"symbol": "ABC", "strategy": "breakout", "timestamp": "2026-12-21T10:00:00",
         "verdict": "CAUTION", "risk_flags": ["LATE_ENTRY", "WEAK_VOLUME"]},
        {"symbol": "XYZ", "strategy": "breakout", "timestamp": "2026-12-21T10:00:00",
         "verdict": "REJECT", "risk_flags": ["LATE_ENTRY"]},
    ]
    result = advisor.update_trade_outcomes([
        {"symbol": "ABC", "strategy": "breakout", "candidate_timestamp": "2026-12-21T10:00:00", "net_pnl": -250},
        {"symbol": "ABC", "strategy": "breakout", "candidate_timestamp": "different-time", "net_pnl": 900},
    ])
    assert result["matched_trades"] == 1
    assert result["by_verdict"]["CAUTION"]["net_pnl"] == -250
    assert result["by_risk_flag"]["LATE_ENTRY"]["trades"] == 1
    assert "REJECT" not in result["by_verdict"]


def test_ai_negative_score_adjustment_can_block_borderline_setup():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "APPROVE", "confidence": 90, "score_adjustment": -8},
        score=80, required_score=75,
    )
    assert result["ai_penalty"] == -8
    assert result["effective_score"] == 72
    assert result["blocked"] is True


def test_ai_positive_adjustment_cannot_promote_weak_setup():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "APPROVE", "confidence": 99, "score_adjustment": 10},
        score=70, required_score=75,
    )
    assert result["ai_penalty"] == 0
    assert result["effective_score"] == 74
    assert result["ai_bonus"] == 4
    assert result["blocked"] is True  # Four points cannot bridge a five-point gap.


def test_high_confidence_clean_approval_can_bridge_four_points():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "APPROVE", "confidence": 90, "score_adjustment": 4, "risk_flags": []},
        score=66, required_score=70,
    )
    assert result["ai_bonus"] == 4
    assert result["effective_score"] == 70
    assert result["blocked"] is False


def test_ai_bonus_never_offsets_material_risk_flag():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "APPROVE", "confidence": 95, "score_adjustment": 10, "risk_flags": ["HIGH_COST_TO_RISK"]},
        score=66, required_score=70,
    )
    assert result["ai_bonus"] == 0
    assert result["blocked"] is True


def test_low_confidence_ai_adjustment_is_ignored():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 55, "score_adjustment": -15},
        score=80, required_score=75,
    )
    assert result["ai_penalty"] == 0
    assert result["blocked"] is False


def test_high_confidence_reject_remains_hard_veto():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "REJECT", "confidence": 80, "score_adjustment": 0},
        score=90, required_score=75,
    )
    assert result["hard_reject"] is True
    assert result["blocked"] is True


def test_confident_caution_applies_small_penalty():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 80, "score_adjustment": 0},
        score=77, required_score=75,
    )
    assert result["ai_penalty"] == -3
    assert result["blocked"] is True


def test_high_confidence_caution_with_late_entry_risk_is_vetoed():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 75, "score_adjustment": -5,
         "risk_flags": ["EXTREME_RSI_OVERBOUGHT", "LATE_ENTRY_RISK"]},
        score=90, required_score=75,
    )
    assert result["high_risk_caution"] is True
    assert result["blocked"] is True
    assert result["reason"] == "high_risk_caution"


def test_caution_without_specific_risk_flags_is_not_blanket_veto():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 75, "score_adjustment": 0,
         "risk_flags": ["MIXED_EVIDENCE"]},
        score=90, required_score=75,
    )
    assert result["high_risk_caution"] is False


def test_multi_flag_gemini_caution_vetoes_bhel_style_setup():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 65, "score_adjustment": -5,
         "risk_flags": ["HIGH_COST_TO_RISK", "NEGATIVE_RELATIVE_STRENGTH", "WEAK_ADX_REGIME"]},
        score=71, required_score=60,
    )
    assert result["high_risk_caution"] is True
    assert result["blocked"] is True
    assert result["reason"] == "high_risk_caution"


def test_single_moderate_caution_flag_does_not_blanket_veto():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 65, "score_adjustment": -2,
         "risk_flags": ["NEGATIVE_RELATIVE_STRENGTH"]},
        score=80, required_score=60,
    )
    assert result["high_risk_caution"] is False
    assert result["blocked"] is False


def test_dec24_inoxwind_caution_flags_veto_weak_adx_and_moderate_cost():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 65, "score_adjustment": 0,
         "risk_flags": ["MODERATE_COST_TO_RISK", "WEAK_ADX_REGIME"]},
        score=80, required_score=65,
    )
    assert result["high_risk_caution"] is True
    assert result["blocked"] is True


def test_dec24_indusindbk_caution_flags_veto_elevated_rsi_and_weak_adx():
    result = GeminiAdvisor.entry_score_gate(
        {"verdict": "CAUTION", "confidence": 65, "score_adjustment": -5,
         "risk_flags": ["ELEVATED_RSI", "WEAK_ADX_REGIME"]},
        score=80, required_score=65,
    )
    assert result["high_risk_caution"] is True
    assert result["blocked"] is True



def test_gemini_primary_gate_accepts_confident_rise_only():
    result = GeminiAdvisor.directional_gate({"direction":"RISE","verdict":"APPROVE","confidence":78,"probabilities":{"rise":68,"fall":18,"sideways":14}})
    assert result["approved"] is True and result["action"] == "BUY"


def test_gemini_primary_gate_rejects_fall_for_long_only_cash():
    result = GeminiAdvisor.directional_gate({"direction":"FALL","verdict":"APPROVE","confidence":90,"probabilities":{"rise":5,"fall":85,"sideways":10}})
    assert result["approved"] is False and result["action"] == "SELL"
    assert result["reason"] == "gemini_bearish_no_long_entry"


def test_gemini_primary_gate_waits_on_sideways_or_low_confidence():
    side = GeminiAdvisor.directional_gate({"direction":"SIDEWAYS","verdict":"CAUTION","confidence":90,"probabilities":{"rise":20,"fall":20,"sideways":60}})
    weak = GeminiAdvisor.directional_gate({"direction":"RISE","verdict":"APPROVE","confidence":58,"probabilities":{"rise":75,"fall":15,"sideways":10}})
    assert not side["approved"] and not weak["approved"] and weak["action"] == "WAIT"


def test_gemini_primary_gate_fails_closed_when_review_missing():
    result = GeminiAdvisor.directional_gate(None)
    assert not result["approved"] and result["reason"] == "gemini_review_unavailable"
