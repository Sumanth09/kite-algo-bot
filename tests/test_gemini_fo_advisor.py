from intelligence.gemini_fo_advisor import FOGeminiAdvisor


def _review(direction="CE", verdict="APPROVE", confidence=82, rise=78, fall=10, sideways=12):
    return {"direction": direction, "verdict": verdict, "confidence": confidence,
            "rise_probability": rise, "fall_probability": fall, "sideways_probability": sideways}


def test_gemini_fo_gate_approves_clear_call_setup():
    trend = {"rsi": 58, "vwap": 25000, "futures_last": 25020}
    gate = FOGeminiAdvisor.decision_gate(_review(), trend)
    assert gate["approved"] is True
    assert gate["direction"] == "CE"


def test_gemini_fo_gate_approves_clear_put_setup():
    trend = {"rsi": 43, "vwap": 25000, "futures_last": 24980}
    gate = FOGeminiAdvisor.decision_gate(_review("PE", rise=12, fall=76, sideways=12), trend)
    assert gate["approved"] is True
    assert gate["direction"] == "PE"


def test_gemini_fo_gate_rejects_low_confidence_and_sideways():
    trend = {"rsi": 55, "vwap": 25000, "futures_last": 25010}
    assert not FOGeminiAdvisor.decision_gate(_review(confidence=60), trend)["approved"]
    assert not FOGeminiAdvisor.decision_gate(_review("WAIT"), trend)["approved"]


def test_gemini_fo_gate_keeps_hard_exhaustion_and_data_guards():
    assert not FOGeminiAdvisor.decision_gate(_review(), {"rsi": 74, "vwap": 25000, "futures_last": 25010})["approved"]
    assert not FOGeminiAdvisor.decision_gate(_review("PE", rise=10, fall=80, sideways=10),
        {"rsi": 25, "vwap": 25000, "futures_last": 24980})["approved"]
    assert not FOGeminiAdvisor.decision_gate(_review(), {"rsi": 55, "vwap": None, "futures_last": 25010})["approved"]


def test_gemini_fo_gate_fails_closed_when_ai_unavailable():
    assert not FOGeminiAdvisor.decision_gate(None, {"rsi": 55, "vwap": 25000, "futures_last": 25010})["approved"]


def test_gemini_fo_gate_rejects_material_risk_flags():
    review = _review()
    review["risk_flags"] = ["FALSE_BREAKOUT_RISK"]
    assert not FOGeminiAdvisor.decision_gate(review, {"rsi": 55, "vwap": 25000, "futures_last": 25010})["approved"]
