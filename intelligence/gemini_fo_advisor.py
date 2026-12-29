"""Gemini-primary directional analyst for the paper-only F&O engine.

Gemini selects CE, PE or WAIT from completed market data. This module never
places broker orders and cannot override deterministic execution/risk controls.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "logs" / "fo_gemini_decisions.jsonl"


class FOGeminiAdvisor:
    def __init__(self):
        self._lock = threading.RLock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._recent: list[dict[str, Any]] = []
        self.submitted = 0
        self.completed = 0
        self.errors = 0
        self.last_error = None

    def review(self, symbol: str, trend: dict[str, Any], trade_history: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """Synchronously obtain one primary decision for each fresh completed bar."""
        key = os.getenv("GEMINI_API_KEY", "").strip()
        if not key:
            self.last_error = "GEMINI_API_KEY is not configured"
            return None
        stamp = str(trend.get("bar_timestamp") or "")
        if not stamp:
            self.last_error = "Missing completed-bar timestamp"
            return None
        identity = f"{symbol}|{stamp}"
        with self._lock:
            if identity in self._cache:
                return dict(self._cache[identity])
        model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        candidate = {
            "underlying": symbol,
            "completed_bar_timestamp": stamp,
            "recent_5m_candles": trend.get("recent_5m_candles", [])[-30:],
            "spot": trend.get("last"),
            "rsi_14": trend.get("rsi"),
            "ema9_5m": trend.get("ema9"),
            "ema21_5m": trend.get("ema21"),
            "ema9_15m": trend.get("ema9_15m"),
            "ema21_15m": trend.get("ema21_15m"),
            "futures_price": trend.get("futures_last"),
            "futures_session_vwap": trend.get("vwap"),
            "deterministic_ce_score_context_only": trend.get("ce_score"),
            "deterministic_pe_score_context_only": trend.get("pe_score"),
            "indicator_checks_context_only": trend.get("checks", {}),
        }
        prompt = {
            "task": "Act as the primary independent intraday analyst for an Indian index-options paper-trading engine. Choose CE, PE or WAIT for NIFTY/BANKNIFTY over the next 15-45 minutes.",
            "instructions": [
                "Read the chronological 5-minute OHLCV candles yourself: structure, wicks, failed breaks, momentum, volume and reversals. Cross-check 5m/15m EMA, RSI and front-month futures VWAP.",
                "Compare the bullish and bearish cases. Do not blindly follow deterministic scores or a preselected direction; they are context only.",
                "CE means the underlying is expected to rise; PE means the underlying is expected to fall. If evidence is mixed, late, exhausted or incomplete, choose WAIT.",
                "Return JSON only with direction (CE, PE, WAIT), verdict (APPROVE, CAUTION, REJECT), confidence (0-100), rise_probability, fall_probability, sideways_probability (0-100, total about 100), reasons (up to 4 concise items), and risk_flags.",
                "APPROVE only when the evidence is clear and the probability advantage is meaningful. Do not invent news, events, data or volume.",
                "You are the primary directional decision-maker, not the execution or risk manager. Never set quantity, premium stop, target, or override stale-data, contract-liquidity, spread, sizing, daily-loss, one-position or square-off safeguards."
            ],
            "recent_closed_f_and_o_outcomes": [
                {"underlying": t.get("underlying"), "side": t.get("side"), "net_pnl": t.get("net_pnl"),
                 "exit_reason": t.get("exit_reason"), "opened_at": t.get("opened_at"), "closed_at": t.get("closed_at")}
                for t in (trade_history or [])[:12]
            ],
            "learning_rule": "Use recent outcomes only as weak context to identify recurring failure patterns. Do not blacklist an underlying, do not overfit a single loss, and do not assume a past winning side predicts the next move.",
            "market_snapshot": candidate,
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            with self._lock:
                self.submitted += 1
            response = requests.post(
                url, params={"key": key},
                json={"contents": [{"role": "user", "parts": [{"text": json.dumps(prompt)}]}],
                      "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}},
                timeout=18,
            )
            response.raise_for_status()
            raw = response.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
            direction = str(parsed.get("direction", "WAIT")).upper()
            if direction not in {"CE", "PE", "WAIT"}:
                direction = "WAIT"
            verdict = str(parsed.get("verdict", "CAUTION")).upper()
            if verdict not in {"APPROVE", "CAUTION", "REJECT"}:
                verdict = "CAUTION"
            def number(name):
                try:
                    return max(0.0, min(100.0, float(parsed.get(name, 0))))
                except (TypeError, ValueError):
                    return 0.0
            probs = {k: number(f"{k}_probability") for k in ("rise", "fall", "sideways")}
            total = sum(probs.values())
            if total:
                probs = {k: round(v * 100 / total, 1) for k, v in probs.items()}
            result = {
                "underlying": symbol, "bar_timestamp": stamp, "direction": direction, "verdict": verdict,
                "confidence": number("confidence"), "rise_probability": probs["rise"],
                "fall_probability": probs["fall"], "sideways_probability": probs["sideways"],
                "reasons": [str(x)[:180] for x in (parsed.get("reasons") or [])[:4]],
                "risk_flags": [str(x)[:180] for x in (parsed.get("risk_flags") or [])[:6]],
                "model": model, "analysed_at": datetime.now(timezone.utc).isoformat(),
                "mode": "GEMINI_PRIMARY_FO_DECISION",
            }
            with self._lock:
                self._cache[identity] = result
                self._recent.insert(0, result)
                self._recent = self._recent[:100]
                self.completed += 1
                self.last_error = None
            HISTORY.parent.mkdir(parents=True, exist_ok=True)
            with HISTORY.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(result, default=str) + "\n")
            return dict(result)
        except Exception as exc:
            with self._lock:
                self.errors += 1
                self.last_error = str(exc)[:300]
            return None

    @staticmethod
    def decision_gate(review: dict[str, Any] | None, trend: dict[str, Any]) -> dict[str, Any]:
        """Fail closed on weak AI calls and retain non-overridable exhaustion guards."""
        if not isinstance(review, dict):
            return {"approved": False, "direction": "WAIT", "reason": "gemini_unavailable_or_error"}
        direction = str(review.get("direction", "WAIT")).upper()
        verdict = str(review.get("verdict", "CAUTION")).upper()
        confidence = float(review.get("confidence", 0) or 0)
        rise = float(review.get("rise_probability", 0) or 0)
        fall = float(review.get("fall_probability", 0) or 0)
        side = float(review.get("sideways_probability", 0) or 0)
        if direction not in {"CE", "PE"}:
            return {"approved": False, "direction": "WAIT", "reason": "gemini_wait_or_unclear"}
        rsi = float(trend.get("rsi", 50) or 50)
        if direction == "CE" and rsi >= 72:
            return {"approved": False, "direction": "WAIT", "reason": "hard_guard_overbought_rsi"}
        if direction == "PE" and rsi <= 28:
            return {"approved": False, "direction": "WAIT", "reason": "hard_guard_oversold_rsi"}
        if trend.get("vwap") is None or trend.get("futures_last") is None:
            return {"approved": False, "direction": "WAIT", "reason": "hard_guard_missing_futures_vwap"}
        risk_flags = [str(x).upper() for x in (review.get("risk_flags") or [])]
        severe_flags = ("EVENT_RISK", "EXTREME_VOLATILITY", "FALSE_BREAKOUT", "DATA_GAP", "INVALID_DATA")
        if any(flag in item for item in risk_flags for flag in severe_flags):
            return {"approved": False, "direction": "WAIT", "reason": "gemini_flagged_material_risk"}
        relevant = rise if direction == "CE" else fall
        opposing = fall if direction == "CE" else rise
        approved = verdict == "APPROVE" and confidence >= 72 and relevant >= 65 and relevant - max(opposing, side) >= 15
        return {
            "approved": approved, "direction": direction if approved else "WAIT",
            "reason": None if approved else "gemini_confidence_or_probability_below_threshold",
            "confidence": confidence, "rise_probability": rise, "fall_probability": fall,
            "sideways_probability": side,
        }

    def status(self) -> dict[str, Any]:
        return {
            "provider": "Google Gemini", "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            "configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
            "mode": "GEMINI_PRIMARY_FO_DECISION", "submitted": self.submitted,
            "completed": self.completed, "errors": self.errors, "last_error": self.last_error,
            "recent": list(self._recent[:20]),
        }


FO_GEMINI = FOGeminiAdvisor()
