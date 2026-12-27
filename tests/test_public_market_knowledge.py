from intelligence.public_market_knowledge import PublicTradingKnowledge


def test_public_knowledge_is_advisory_and_empty_safe(tmp_path):
    knowledge = PublicTradingKnowledge(tmp_path / "knowledge.json")
    status = knowledge.status()
    assert status["mode"] == "PUBLIC_RESEARCH_ADVISORY_ONLY"
    assert status["execution_authority"] is False
    context = knowledge.gemini_context()
    assert context["public_discussion_examples"] == []
    assert context["official_risk_principles"]


def test_public_knowledge_refresh_parses_rss_and_persists(tmp_path, monkeypatch):
    class Response:
        content = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
        <entry><title>Intraday breakout risk and stop loss lessons</title>
        <summary>Discuss volume, slippage and risk control</summary>
        <link href="https://www.reddit.com/r/IndiaAlgoTrading/comments/abc/test/"/>
        <updated>2026-12-24T10:00:00Z</updated></entry></feed>'''
        def raise_for_status(self): pass
    monkeypatch.setattr("intelligence.public_market_knowledge.requests.get", lambda *a, **k: Response())
    knowledge = PublicTradingKnowledge(tmp_path / "knowledge.json")
    status = knowledge.refresh()
    assert status["community_items"] == 1
    assert "unverified" in knowledge.gemini_context()["instruction"]
    restored = PublicTradingKnowledge(tmp_path / "knowledge.json")
    assert restored.status()["community_items"] == 1


def test_gemini_context_filters_public_posts_to_candidate_setup(tmp_path):
    knowledge = PublicTradingKnowledge(tmp_path / "knowledge.json")
    knowledge.state = {"items": [
        {"source": "community", "title": "Intraday breakout risk and volume lessons",
         "summary": "False breakout and late entry risk", "risk_topic": True},
        {"source": "community", "title": "Long term valuation discussion",
         "summary": "Portfolio valuation and investing", "risk_topic": True},
    ]}
    context = knowledge.gemini_context(candidate={
        "symbol": "ABC", "sector": "industrials", "strategy": "breakout",
        "market_regime": "uptrend", "entry_features": {"breakout": True},
    })
    assert context["matched_discussion_count"] == 1
    assert "breakout" in context["public_discussion_examples"][0]["title"].lower()
    assert context["execution_authority"] is False
