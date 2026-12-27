"""Bounded, evidence-based paper learning; historical patterns adjust confidence, never blacklist symbols or setups."""
from __future__ import annotations
import json
from collections import defaultdict
from pathlib import Path


class AdaptiveController:
    MIN_SAMPLE = 8
    WINDOW = 30
    SYMBOL_WINDOW = 5
    FEATURE_WINDOW = 200
    FEATURE_SCALES = {
        "relative_volume": 1.0,
        "relative_strength_vs_index_pct": 3.0,
        "ema_gap_pct": 1.0,
        "rsi14": 15.0,
        "return_20_bars_pct": 5.0,
        "stop_distance_pct": 1.0,
        "breakout": 1.0,
        "pullback": 1.0,
        "trend_continuation": 1.0,
    }

    def __init__(self, path):
        self.path = Path(path)
        self.outcomes = defaultdict(list)
        self.symbol_outcomes = defaultdict(list)
        self.feature_outcomes = []
        self.processed_trade_ids = set()
        self.last_regime = "unknown"
        self.last_strategy = "—"
        self.last_threshold = 65.0
        self.last_loss_guard = False
        try:
            raw = json.loads(self.path.read_text())
            for key, values in raw.get("outcomes", {}).items():
                self.outcomes[key] = [float(x) for x in values][-self.WINDOW:]
            for key, values in raw.get("symbol_outcomes", {}).items():
                self.symbol_outcomes[key] = [float(x) for x in values][-self.SYMBOL_WINDOW:]
            self.feature_outcomes = [x for x in raw.get("feature_outcomes", []) if isinstance(x, dict)][-self.FEATURE_WINDOW:]
            self.processed_trade_ids = set(raw.get("processed_trade_ids", []))
        except (OSError, ValueError, TypeError):
            pass

    @staticmethod
    def _trade_id(trade):
        return "|".join(str(trade.get(k, "")) for k in
                        ("symbol", "opened_at", "closed_at", "strategy", "net_pnl"))

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = {
            "outcomes": dict(self.outcomes),
            "symbol_outcomes": dict(self.symbol_outcomes),
            "feature_outcomes": self.feature_outcomes[-self.FEATURE_WINDOW:],
            "processed_trade_ids": sorted(self.processed_trade_ids)[-5000:],
        }
        tmp.write_text(json.dumps(payload, separators=(",", ":")))
        tmp.replace(self.path)

    def seed_from_trades(self, trades):
        changed = False
        for trade in trades:
            if not isinstance(trade, dict) or not trade.get("symbol"):
                continue
            try:
                pnl = float(trade.get("net_pnl"))
            except (TypeError, ValueError):
                continue
            trade_id = self._trade_id(trade)
            if trade_id in self.processed_trade_ids:
                continue
            key = str(trade["symbol"]).upper()
            self.symbol_outcomes[key].append(pnl)
            self.symbol_outcomes[key] = self.symbol_outcomes[key][-self.SYMBOL_WINDOW:]
            features = trade.get("entry_features")
            if isinstance(features, dict) and features:
                self.feature_outcomes.append({
                    "regime": trade.get("regime", "unknown"),
                    "strategy": trade.get("strategy", "unknown"),
                    "features": features,
                    "net_pnl": pnl,
                })
                self.feature_outcomes = self.feature_outcomes[-self.FEATURE_WINDOW:]
            self.processed_trade_ids.add(trade_id)
            changed = True
        if changed:
            self._save()

    def record(self, regime, strategy, net_pnl, symbol=None, trade_id=None, features=None):
        value = float(net_pnl)
        if trade_id and trade_id in self.processed_trade_ids:
            return
        key = f"{regime or 'unknown'}|{strategy or 'unknown'}"
        self.outcomes[key].append(value)
        self.outcomes[key] = self.outcomes[key][-self.WINDOW:]
        if symbol:
            symbol_key = str(symbol).upper()
            self.symbol_outcomes[symbol_key].append(value)
            self.symbol_outcomes[symbol_key] = self.symbol_outcomes[symbol_key][-self.SYMBOL_WINDOW:]
        if isinstance(features, dict) and features:
            self.feature_outcomes.append({
                "regime": regime or "unknown", "strategy": strategy or "unknown",
                "features": features, "net_pnl": value,
            })
            self.feature_outcomes = self.feature_outcomes[-self.FEATURE_WINDOW:]
        if trade_id:
            self.processed_trade_ids.add(trade_id)
        self._save()

    @classmethod
    def _feature_distance(cls, left, right):
        distances = []
        for key, scale in cls.FEATURE_SCALES.items():
            try:
                a, b = float(left[key]), float(right[key])
            except (KeyError, TypeError, ValueError):
                continue
            if not (abs(a) < float("inf") and abs(b) < float("inf")):
                continue
            distances.append(min(3.0, abs(a - b) / scale))
        return sum(distances) / len(distances) if len(distances) >= 4 else None

    def evaluate(self, regime, raw_scores, symbol=None, features=None):
        adjusted, stats = {}, {}
        regime_loss_guard = False
        best_similarity = {}
        vetoes = {}
        for strategy, score in raw_scores.items():
            values = self.outcomes.get(f"{regime}|{strategy}", [])
            n = len(values)
            win_rate = sum(x > 0 for x in values) / n if n else None
            avg = sum(values) / n if n else None
            adj = 0.0
            if n >= self.MIN_SAMPLE:
                scale = max(1.0, sum(abs(x) for x in values) / n)
                edge = max(-1.0, min(1.0, (win_rate - .5) * 1.5 + avg / scale))
                adj = max(-12.0, min(12.0, edge * 12.0))
            loss_rate = (sum(x <= 0 for x in values) / n) if n else 0.0
            loss_penalty = 0.0
            if n >= 3 and avg is not None and avg < 0 and loss_rate >= (2 / 3):
                loss_penalty = -min(10.0, 5.0 + (loss_rate - (2 / 3)) * 15.0)
                regime_loss_guard = True
            if n >= 4 and avg is not None and avg < 0 and loss_rate >= .75:
                loss_penalty = -10.0
                regime_loss_guard = True
            adj += loss_penalty

            symbol_values = self.symbol_outcomes.get(str(symbol).upper(), []) if symbol else []
            recent = symbol_values[-3:]
            symbol_penalty = 0.0
            if recent and recent[-1] < 0:
                symbol_penalty = -5.0
            if recent and recent[-1] <= -1000.0:
                symbol_penalty = -8.0
            if len(recent) >= 3 and sum(x <= 0 for x in recent) >= 2 and sum(recent) < 0:
                symbol_penalty = -10.0

            comparable = []
            if isinstance(features, dict):
                for item in self.feature_outcomes:
                    if item.get("regime") != regime or item.get("strategy") != strategy:
                        continue
                    distance = self._feature_distance(features, item.get("features", {}))
                    if distance is not None and distance <= 1.0:
                        comparable.append((distance, float(item.get("net_pnl", 0.0))))
            comparable.sort(key=lambda x: x[0])
            comparable = comparable[:12]
            similar_n = len(comparable)
            similar_losses = sum(pnl <= 0 for _, pnl in comparable)
            similar_loss_rate = similar_losses / similar_n if similar_n else 0.0
            similar_avg = sum(pnl for _, pnl in comparable) / similar_n if similar_n else None
            similarity_penalty = 0.0
            if similar_n >= 3 and similar_avg is not None and similar_avg < 0 and similar_loss_rate >= 2 / 3:
                similarity_penalty = -8.0
            if similar_n >= 5 and similar_avg is not None and similar_avg < 0 and similar_loss_rate >= .75:
                similarity_penalty = -12.0
            # Three or more independent net-losing observations can veto a pattern.
            # One or two losses only reduce confidence; no symbol is ever blocked.
            regime_veto = n >= 3 and avg is not None and avg < 0 and loss_rate >= .75
            similar_veto = similar_n >= 3 and similar_avg is not None and similar_avg < 0 and similar_loss_rate >= .75
            pattern_veto = bool(regime_veto or similar_veto)
            if pattern_veto:
                vetoes[strategy] = {"reason": "repeated_losing_regime_strategy" if regime_veto else "repeated_losing_similar_features",
                    "sample": n if regime_veto else similar_n,
                    "loss_rate_pct": round((loss_rate if regime_veto else similar_loss_rate)*100, 1),
                    "average_net_pnl": round(avg if regime_veto else similar_avg, 2)}
            adjusted[strategy] = round(float(score) + adj + symbol_penalty + similarity_penalty, 2)
            stats[strategy] = {
                "trades": n,
                "win_rate": round(win_rate * 100, 1) if win_rate is not None else None,
                "avg_net_pnl": round(avg, 2) if avg is not None else None,
                "score_adjustment": round(adj, 2),
                "regime_loss_penalty": round(loss_penalty, 2),
                "symbol_loss_penalty": round(symbol_penalty, 2),
                "symbol_trades": len(symbol_values),
                "pattern_veto": pattern_veto,
                "similar_setup_trades": similar_n,
                "similar_setup_loss_rate_pct": round(similar_loss_rate * 100, 1) if similar_n else None,
                "similar_setup_avg_net_pnl": round(similar_avg, 2) if similar_avg is not None else None,
                "similar_setup_score_penalty": similarity_penalty,
                "ready": n >= self.MIN_SAMPLE,
            }
            best_similarity[strategy] = {
                "comparable_trades": similar_n,
                "loss_rate_pct": round(similar_loss_rate * 100, 1) if similar_n else None,
                "average_net_pnl": round(similar_avg, 2) if similar_avg is not None else None,
                "score_penalty": similarity_penalty,
                "decision": "reduce_confidence" if similarity_penalty else "no_strong_loss_similarity",
            }
        base_threshold = 78.0 if regime == "high_volatility" else (72.0 if regime == "downtrend" else 65.0)
        threshold = base_threshold + (5.0 if regime_loss_guard else 0.0)
        if any(v.get("similar_setup_score_penalty", 0) <= -8 for v in stats.values()):
            threshold += 3.0
        self.last_regime, self.last_threshold = regime, threshold
        self.last_loss_guard = regime_loss_guard
        self.last_strategy = max(adjusted, key=adjusted.get) if adjusted else "—"
        return {
            "scores": adjusted, "stats": stats, "vetoes": vetoes, "symbol_vetoes": {},
            "similarity_checks": best_similarity, "threshold": threshold,
            "preferred_strategy": self.last_strategy,
            "learning_min_trades": self.MIN_SAMPLE,
            "loss_guard_active": regime_loss_guard,
        }

    def status(self):
        grouped = {}
        for key, values in self.outcomes.items():
            regime, strategy = key.split("|", 1)
            grouped.setdefault(regime, {})[strategy] = {
                "trades": len(values),
                "win_rate": round(100 * sum(x > 0 for x in values) / len(values), 1) if values else None,
                "net_pnl": round(sum(values), 2),
            }
        symbols = {
            key: {
                "trades": len(values),
                "losses": sum(x < 0 for x in values),
                "recent_net_pnl": round(sum(values[-3:]), 2),
                "last_net_pnl": round(values[-1], 2) if values else None,
            }
            for key, values in self.symbol_outcomes.items()
        }
        return {
            "enabled": True, "mode": "FEATURE_SIMILARITY_LOSS_LEARNING",
            "current_regime": self.last_regime, "preferred_strategy": self.last_strategy,
            "entry_threshold": self.last_threshold, "loss_guard_active": self.last_loss_guard,
            "minimum_trades_before_positive_learning": self.MIN_SAMPLE,
            "similar_setup_rule": "compare same regime + strategy using relative volume, relative strength, EMA gap, RSI, 20-bar return, stop distance and setup flags; three or more similar net-losing observations can veto that pattern, never a symbol",
            "symbol_rule": "symbol history only adjusts confidence; no symbol blacklist or hard symbol veto",
            "feature_memory_samples": len(self.feature_outcomes),
            "legacy_trades_without_feature_snapshots": "used for regime/strategy and symbol outcome summaries, not falsely treated as feature-level matches",
            "performance": grouped, "symbol_performance": symbols,
            "risk_limits_adaptive": False,
        }
