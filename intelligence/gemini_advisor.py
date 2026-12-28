"""Primary Gemini directional decision service for the intelligence paper engine.

Gemini decides RISE/FALL/SIDEWAYS for each qualified candidate. Hard execution,
data-quality, sizing and intraday risk controls remain deterministic.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from intelligence.public_market_knowledge import PublicTradingKnowledge

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "logs" / "intelligent_ai_advice.jsonl"
QUOTA_STATE = ROOT / "logs" / "intelligent_ai_quota.json"


class GeminiAdvisor:
    def __init__(self):
        self._queue: queue.Queue = queue.Queue(maxsize=100)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._results: dict[str, dict[str, Any]] = {}
        self._item_errors: dict[str, str] = {}
        self._timeouts = 0
        self._recent: list[dict[str, Any]] = []
        self._learning_context: dict[str, Any] = {"matched_trades": 0, "by_verdict": {}, "by_risk_flag": {}}
        self._seen: set[str] = set()
        self._submitted = 0
        self._completed = 0
        self._errors = 0
        self._last_error = None
        self._last_call_at = None
        self._last_success_at = None
        self._daily_date = datetime.now().date().isoformat()
        self._daily_submitted = 0
        self._max_daily_calls = max(0, int(os.getenv("GEMINI_MAX_DAILY_CALLS", "0")))  # 0 = no application-level daily cap
        self._load_history()
        threading.Thread(target=self._worker, name="gemini-advisor", daemon=True).start()

    def _load_history(self):
        try:
            if HISTORY.exists():
                lines = HISTORY.read_text().splitlines()[-200:]
                self._recent = [json.loads(x) for x in lines if x.strip()]
                self._completed = len(self._recent)
        except Exception:
            self._recent = []
        try:
            saved = json.loads(QUOTA_STATE.read_text())
            if saved.get("date") == self._daily_date:
                self._daily_submitted = int(saved.get("submitted", 0))
        except Exception:
            self._daily_submitted = 0

    def update_trade_outcomes(self, trades: list[dict[str, Any]]) -> dict[str, Any]:
        """Learn only from exact symbol+strategy+candidate-time joins."""
        with self._lock:
            advice = list(self._recent)
        lookup = {(str(a.get("symbol")), str(a.get("strategy")), str(a.get("timestamp"))): a for a in advice}
        verdicts: dict[str, dict[str, Any]] = {}
        flags: dict[str, dict[str, Any]] = {}
        matched = 0
        for trade in trades:
            key = (str(trade.get("symbol")), str(trade.get("strategy")), str(trade.get("candidate_timestamp")))
            item = lookup.get(key)
            if not item:
                continue
            try:
                pnl = float(trade.get("net_pnl", 0) or 0)
            except (TypeError, ValueError):
                continue
            matched += 1
            verdict = str(item.get("verdict", "UNKNOWN")).upper()
            row = verdicts.setdefault(verdict, {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0})
            row["trades"] += 1
            row["wins"] += int(pnl > 0)
            row["losses"] += int(pnl < 0)
            row["net_pnl"] += pnl
            for flag in item.get("risk_flags", [])[:4]:
                f = flags.setdefault(str(flag)[:80], {"trades": 0, "wins": 0, "net_pnl": 0.0})
                f["trades"] += 1
                f["wins"] += int(pnl > 0)
                f["net_pnl"] += pnl
        for group in (verdicts, flags):
            for row in group.values():
                row["net_pnl"] = round(row["net_pnl"], 2)
                row["win_rate_pct"] = round(100 * row["wins"] / max(1, row["trades"]), 1)
        context = {"matched_trades": matched, "by_verdict": verdicts, "by_risk_flag": flags,
                   "rule": "Exact joins only; net P&L after estimated charges; small samples are not proof."}
        with self._lock:
            self._learning_context = context
        return context

    def _save_quota(self):
        try:
            QUOTA_STATE.parent.mkdir(parents=True, exist_ok=True)
            QUOTA_STATE.write_text(json.dumps({"date": self._daily_date, "submitted": self._daily_submitted}))
        except OSError:
            pass

    @staticmethod
    def _identity(candidate: dict[str, Any]) -> str:
        return f"{candidate.get('symbol')}|{candidate.get('timestamp')}"

    def review(self, candidate: dict[str, Any], timeout: float = 32.0):
        """Wait for Gemini primary direction; callers must fail closed on None."""
        identity = self._identity(candidate)
        with self._condition:
            cached = self._results.get(identity)
            if cached:
                return dict(cached)
        self.submit(candidate)
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            while identity not in self._results and identity not in self._item_errors:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._timeouts += 1
                    return None
                self._condition.wait(remaining)
            result = self._results.get(identity)
            return dict(result) if result else None

    def submit(self, candidate: dict[str, Any]) -> bool:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            return False
        identity = f"{candidate.get('symbol')}|{candidate.get('timestamp')}"
        with self._lock:
            if identity in self._seen:
                return False
            today = datetime.now().date().isoformat()
            if today != self._daily_date:
                self._daily_date, self._daily_submitted = today, 0
            if self._max_daily_calls > 0 and self._daily_submitted >= self._max_daily_calls:
                self._last_error = f"Application daily request cap reached ({self._max_daily_calls} requests)"
                return False
            self._seen.add(identity)
            if len(self._seen) > 5000:
                self._seen = set(list(self._seen)[-2500:])
            try:
                self._queue.put_nowait(dict(candidate))
                self._submitted += 1
                self._daily_submitted += 1
                self._save_quota()
                return True
            except queue.Full:
                self._seen.discard(identity)
                self._last_error = "AI queue full; candidate skipped"
                return False

    def _worker(self):
        while True:
            item = self._queue.get()
            try:
                result = self._analyse(item)
                with self._lock:
                    self._recent.insert(0, result)
                    self._recent = self._recent[:500]
                    self._completed += 1
                    self._results[self._identity(item)] = result
                    self._condition.notify_all()
                    self._last_success_at = result["analysed_at"]
                    self._last_error = None
                HISTORY.parent.mkdir(parents=True, exist_ok=True)
                with HISTORY.open("a") as fh:
                    fh.write(json.dumps(result, default=str) + "\n")
            except Exception as exc:
                with self._lock:
                    self._errors += 1
                    self._last_error = str(exc)[:300]
                    self._item_errors[self._identity(item)] = self._last_error
                    self._condition.notify_all()
            finally:
                self._queue.task_done()

    def _analyse(self, c: dict[str, Any]) -> dict[str, Any]:
        key = os.getenv("GEMINI_API_KEY", "").strip()
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        public_context = PublicTradingKnowledge().gemini_context(candidate=c)
        prompt = {
            "task": "You are the primary directional analyst for an Indian cash-equity intraday paper-trading engine. Forecast RISE, FALL or SIDEWAYS over the next 30-60 minutes from the supplied snapshot. Probabilities are estimates, never guarantees.",
            "rules": [
                "Return JSON only: direction (RISE, FALL, SIDEWAYS), rise_probability, fall_probability, sideways_probability (0-100, sum about 100), horizon_minutes (30 or 60), verdict (APPROVE, CAUTION, REJECT), confidence (0-100), reasons (at most 3), risk_flags.",
                "Analyse chronological recent_1m_candles OHLCV: candle bodies/wicks, higher highs/lows, failed breakouts, volume confirmation and momentum. Combine with EMA, VWAP, RSI, ATR, index/sector context and execution-cost metrics.",
                "Explicitly compare bullish and bearish cases. Do not infer direction from strategy label or technical_score alone. Direction must reflect your independent reading of price/volume evidence.",
                "Do not invent missing data or claim sector/index confirmation unless supplied. If evidence is mixed or incomplete, choose SIDEWAYS or CAUTION and lower confidence.",
                "Use gemini_outcome_learning only as weak calibration from exact-matched closed trades; small samples are not proof. Evaluate this setup, not just a symbol's past losses.",
                "You are the primary direction decision-maker, but never issue orders, set quantity, or override deterministic data-quality, stop-loss, sizing, cost or intraday risk controls.",
                "This is long-only cash equity: RISE may qualify for BUY; FALL means do not buy and do not propose an unsupported short; SIDEWAYS means wait.",
                "A high-confidence REJECT must identify a concrete failure mode, not merely express uncertainty."
            ],
            "gemini_outcome_learning": self._learning_context,
            "public_market_knowledge": public_context,
            "candidate": c
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        response = requests.post(
            url,
            params={"key": key},
            json={
                "contents": [{"role": "user", "parts": [{"text": json.dumps(prompt)}]}],
                "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
            },
            timeout=25,
        )
        response.raise_for_status()
        body = response.json()
        text = body["candidates"][0]["content"]["parts"][0]["text"]
        if not text:
            raise RuntimeError("Gemini returned no text output")
        parsed = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
        verdict = str(parsed.get("verdict", "CAUTION")).upper()
        if verdict not in {"APPROVE", "CAUTION", "REJECT"}: verdict = "CAUTION"
        direction = str(parsed.get("direction", "SIDEWAYS")).upper()
        direction = {"UP":"RISE","BULLISH":"RISE","BUY":"RISE","DOWN":"FALL","BEARISH":"FALL","SELL":"FALL","NEUTRAL":"SIDEWAYS","WAIT":"SIDEWAYS"}.get(direction,direction)
        if direction not in {"RISE","FALL","SIDEWAYS"}: direction = "SIDEWAYS"
        def prob(k):
            try: return max(0.0,min(100.0,float(parsed.get(k,0))))
            except (TypeError,ValueError): return 0.0
        probs={"rise":prob("rise_probability"),"fall":prob("fall_probability"),"sideways":prob("sideways_probability")}; total=sum(probs.values())
        if total: probs={k:round(v*100/total,1) for k,v in probs.items()}
        confidence=max(0,min(100,int(float(parsed.get("confidence",0)))))
        try: horizon=max(15,min(120,int(float(parsed.get("horizon_minutes",30)))))
        except (TypeError,ValueError): horizon=30
        return {"symbol":c.get("symbol"),"strategy":c.get("strategy"),"technical_score":c.get("score"),"price":c.get("price"),"timestamp":c.get("timestamp"),"verdict":verdict,"direction":direction,"probabilities":probs,"horizon_minutes":horizon,"confidence":confidence,"reasons":[str(x)[:180] for x in parsed.get("reasons",[])[:3]],"risk_flags":[str(x)[:180] for x in parsed.get("risk_flags",[])[:4]],"model":model,"analysed_at":datetime.now(timezone.utc).isoformat(),"mode":"GEMINI_PRIMARY_DIRECTIONAL_DECISION","public_research_matches":public_context.get("matched_discussion_count",0),"public_research_titles":[x.get("title") for x in public_context.get("public_discussion_examples",[])[:3]]}

    @staticmethod
    def directional_gate(review: dict[str, Any] | None) -> dict[str, Any]:
        """Only a confident, probability-supported RISE can enter this long-only engine."""
        if not isinstance(review,dict): return {"approved":False,"action":"WAIT","reason":"gemini_review_unavailable"}
        direction=str(review.get("direction","SIDEWAYS")).upper(); verdict=str(review.get("verdict","CAUTION")).upper()
        try:
            confidence=float(review.get("confidence",0) or 0); probs=review.get("probabilities") or {}; rise=float(probs.get("rise",0) or 0); fall=float(probs.get("fall",0) or 0); side=float(probs.get("sideways",0) or 0)
        except (TypeError,ValueError,AttributeError): return {"approved":False,"action":"WAIT","reason":"gemini_invalid_probability_output"}
        if direction=="FALL": return {"approved":False,"action":"SELL","reason":"gemini_bearish_no_long_entry","confidence":confidence,"rise_probability":rise,"fall_probability":fall}
        if direction!="RISE": return {"approved":False,"action":"WAIT","reason":"gemini_sideways_or_unclear","confidence":confidence,"rise_probability":rise,"fall_probability":fall,"sideways_probability":side}
        ok=verdict=="APPROVE" and confidence>=65 and rise>=60 and rise>fall
        return {"approved":ok,"action":"BUY" if ok else "WAIT","reason":None if ok else "gemini_bullish_evidence_below_acceptance_threshold","confidence":confidence,"rise_probability":rise,"fall_probability":fall,"sideways_probability":side}

    @staticmethod
    def entry_score_gate(review: dict[str, Any], score: float, required_score: float) -> dict[str, Any]:
        """Apply conservative AI feedback without allowing it to promote weak setups.

        Positive adjustments are normally ignored. A narrow exception allows a
        high-confidence APPROVE to bridge at most four score points when Gemini
        reports no material risk flags. This is a confidence gate, not a replacement
        for deterministic execution, cost, historical-pattern or daily-risk controls.
        """
        verdict = str(review.get("verdict", "CAUTION")).upper()
        confidence = max(0.0, min(100.0, float(review.get("confidence", 0) or 0)))
        raw_adjustment = max(-15.0, min(10.0, float(review.get("score_adjustment", 0) or 0)))
        penalty = min(0.0, max(-8.0, raw_adjustment)) if confidence >= 70 else 0.0
        if verdict == "CAUTION" and confidence >= 75:
            penalty = min(penalty, -3.0)
        hard_reject = verdict == "REJECT" and confidence >= 80
        risk_flags = {str(x).upper() for x in (review.get("risk_flags") or [])}
        # A CAUTION with multiple independent execution/regime warnings must veto
        # the entry even when Gemini confidence is below the single-flag threshold.
        # This closes the BHEL failure: HIGH_COST_TO_RISK + NEGATIVE_RELATIVE_STRENGTH
        # + WEAK_ADX_REGIME was only scored as CAUTION (65%) and was allowed through.
        caution_flags = (
            "EXTREME_RSI", "ELEVATED_RSI", "OVERBOUGHT", "LATE_ENTRY",
            "WEAK_ADX", "HIGH_VOLATILITY", "FALSE_BREAKOUT",
            "HIGH_COST_TO_RISK", "MODERATE_COST_TO_RISK",
            "NEGATIVE_RELATIVE_STRENGTH", "WEAK_RELATIVE_STRENGTH",
            "POOR_REWARD_RISK", "WEAK_TREND",
        )
        matched_caution_flags = {
            flag for flag in caution_flags if any(flag in item for item in risk_flags)
        }
        high_risk_caution = verdict == "CAUTION" and (
            (confidence >= 70 and bool(matched_caution_flags))
            or (confidence >= 60 and len(matched_caution_flags) >= 2)
        )
        # Only strong, clean approvals can bridge a small technical-score gap.
        # Never use a positive AI score to offset any recognised risk flag.
        raw_bonus = max(0.0, raw_adjustment)
        ai_bonus = min(4.0, raw_bonus) if (
            verdict == "APPROVE" and confidence >= 85 and not matched_caution_flags
        ) else 0.0
        effective_score = float(score) + penalty + ai_bonus
        below_threshold = effective_score < float(required_score)
        return {
            "effective_score": round(effective_score, 2),
            "ai_penalty": round(penalty, 2),
            "ai_bonus": round(ai_bonus, 2),
            "hard_reject": hard_reject,
            "high_risk_caution": high_risk_caution,
            "below_threshold": below_threshold,
            "blocked": hard_reject or high_risk_caution or below_threshold,
            "reason": "high_confidence_reject" if hard_reject else "high_risk_caution" if high_risk_caution else "ai_adjusted_score_below_threshold" if below_threshold else None,
        }

    def outcome_audit(self, trades: list[dict[str, Any]]) -> dict[str, Any]:
        """Join only exact candidate snapshots; never infer a verdict from a similar trade."""
        with self._lock:
            advice = list(self._recent)
        by_key = {
            (str(item.get("symbol")), str(item.get("strategy")), str(item.get("timestamp"))): item
            for item in advice
        }
        matched, unmatched = 0, 0
        groups: dict[str, dict[str, Any]] = {}
        for trade in trades:
            key = (str(trade.get("symbol")), str(trade.get("strategy")), str(trade.get("candidate_timestamp")))
            item = by_key.get(key)
            if not item:
                unmatched += 1
                continue
            matched += 1
            verdict = str(item.get("verdict", "UNKNOWN")).upper()
            row = groups.setdefault(verdict, {"matched_trades": 0, "profitable": 0, "losing": 0, "flat": 0, "net_pnl": 0.0})
            row["matched_trades"] += 1
            pnl = float(trade.get("net_pnl", 0) or 0)
            row["profitable" if pnl > 0 else "losing" if pnl < 0 else "flat"] += 1
            row["net_pnl"] += pnl
        for row in groups.values():
            row["net_pnl"] = round(row["net_pnl"], 2)
            row["win_rate_pct"] = round(100 * row["profitable"] / max(1, row["matched_trades"]), 1)
            row["average_net_pnl"] = round(row["net_pnl"] / max(1, row["matched_trades"]), 2)
        return {"matching_rule": "exact symbol + strategy + candidate timestamp",
                "matched_trades": matched, "unmatched_trades": unmatched, "by_verdict": groups,
                "note": "Exact-match outcome audit. Gemini primary direction/verdict is compared with realized net P&L; hard risk controls remain authoritative."}

    def status(self) -> dict[str, Any]:
        configured = bool(os.getenv("GEMINI_API_KEY", "").strip())
        with self._lock:
            return {
                "provider": "Google Gemini",
                "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                "configured": configured,
                "status": "active" if configured else "awaiting_api_key",
                "mode": "GEMINI_PRIMARY_DIRECTIONAL_DECISION",
                "timeouts": self._timeouts,
                "submitted": self._submitted,
                "completed": self._completed,
                "errors": self._errors,
                "queued": self._queue.qsize(),
                "daily_requests": self._daily_submitted,
                "daily_limit": self._max_daily_calls,
                "daily_limit_mode": "unlimited_application_cap" if self._max_daily_calls == 0 else "capped",
                "last_error": self._last_error,
                "last_success_at": self._last_success_at,
                "recent": self._recent[:50],
                "outcome_learning": dict(self._learning_context),
            }
