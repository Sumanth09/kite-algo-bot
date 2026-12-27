"""Trade journal + structured event logs (orders, rejections, risk events).

Everything is appended to CSV/JSONL under ``logs/`` so a full audit trail
survives restarts — required both for debugging and for retail-algo compliance
record-keeping.
"""
from __future__ import annotations

import csv
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

from utils.logger import get_logger
from utils.types import Trade

logger = get_logger("journal")

_LOG_DIR = Path(__file__).resolve().parent.parent / "logs"


class TradeJournal:
    def __init__(self, run_id: str | None = None):
        _LOG_DIR.mkdir(exist_ok=True)
        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self.trades: List[Trade] = []
        self._trade_file = _LOG_DIR / f"trades_{self.run_id}.csv"
        self._order_file = _LOG_DIR / f"orders_{self.run_id}.jsonl"
        self._reject_file = _LOG_DIR / f"rejections_{self.run_id}.jsonl"
        self._risk_file = _LOG_DIR / f"risk_events_{self.run_id}.jsonl"
        self._decision_file = _LOG_DIR / f"decisions_{self.run_id}.jsonl"
        # An empty file is not a written CSV header; treat it as a fresh journal.
        self._trade_header_written = self._trade_file.exists() and self._trade_file.stat().st_size > 0

    # ------------------------------------------------------------------
    def record_trade(self, trade: Trade) -> None:
        self.trades.append(trade)
        row = asdict(trade)
        row["side"] = trade.side.value
        row["exit_reason"] = trade.exit_reason.value
        row["net_pnl"] = trade.net_pnl
        row["return_pct"] = round(trade.return_pct, 3)
        write_header = not self._trade_header_written
        with self._trade_file.open("a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(row.keys()))
            if write_header:
                writer.writeheader()
                self._trade_header_written = True
            writer.writerow(row)

    def _append_jsonl(self, path: Path, payload: Dict) -> None:
        payload = {"ts": datetime.now(timezone.utc).isoformat(), **payload}
        with path.open("a") as fh:
            fh.write(json.dumps(payload, default=str) + "\n")

    def record_order(self, payload: Dict) -> None:
        self._append_jsonl(self._order_file, payload)

    def record_rejection(self, symbol: str, reason: str, context: Dict | None = None) -> None:
        self._append_jsonl(self._reject_file, {"symbol": symbol, "reason": reason,
                                               "context": context or {}})

    def record_risk_event(self, event: str, detail: str) -> None:
        logger.warning("RISK EVENT: %s | %s", event, detail)
        self._append_jsonl(self._risk_file, {"event": event, "detail": detail})

    def record_decision(self, payload: Dict) -> None:
        """Append a per-signal decision record (allowed/blocked + all scores)."""
        self._append_jsonl(self._decision_file, payload)

    def record_skip(self, symbol: str, strategy: str, reason: str, score: float = 0.0) -> None:
        """Log a skipped setup — the 'why we did NOT trade' audit line."""
        self._append_jsonl(self._reject_file,
                           {"symbol": symbol, "strategy": strategy,
                            "reason": reason, "score": round(score, 2), "type": "skip"})
