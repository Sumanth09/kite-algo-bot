"""NSE corporate-announcements connector (best-effort live source).

Pulls corporate announcements / board-meeting / results calendar entries from
NSE's public JSON endpoints and normalises them. Network access, headers and
cookies for NSE are finicky and rate-limited, so this connector is defensive:
any failure logs and returns an empty list rather than raising.

NOTE: verify NSE's current endpoints/terms before relying on this in production;
endpoints change and unofficial scraping may be disallowed. Prefer a licensed
data vendor for live deployment.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from intelligence.events.connectors.base import EventConnector
from intelligence.events.schema import EventType, MarketEvent
from utils.logger import get_logger

logger = get_logger("event.nse")

_ANN_URL = "https://www.nseindia.com/api/corporate-announcements?index=equities"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; algo-bot/1.0)",
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
}

# Map NSE subject keywords to our taxonomy.
_KEYWORD_TYPE = [
    ("board meeting", EventType.BOARD_MEETING),
    ("financial result", EventType.FINANCIAL_RESULTS),
    ("results", EventType.FINANCIAL_RESULTS),
    ("earnings call", EventType.EARNINGS_CALL),
    ("analyst", EventType.ANALYST_MEET),
    ("investor", EventType.INVESTOR_PRESENTATION),
    ("agm", EventType.AGM),
    ("annual general meeting", EventType.AGM),
    ("dividend", EventType.CORPORATE_ACTION),
    ("bonus", EventType.CORPORATE_ACTION),
    ("split", EventType.CORPORATE_ACTION),
    ("launch", EventType.PRODUCT_LAUNCH),
    ("conference", EventType.CONFERENCE),
]


class NSEAnnouncementConnector(EventConnector):
    name = "nse"

    def __init__(self, timeout: float = 6.0):
        self.timeout = timeout
        self._session = None

    def _ensure_session(self):
        if self._session is not None:
            return self._session
        try:
            import requests
        except ImportError:
            logger.warning("requests not installed; NSE connector disabled.")
            return None
        sess = requests.Session()
        sess.headers.update(_HEADERS)
        try:
            # NSE requires a homepage hit first to set cookies.
            sess.get("https://www.nseindia.com", timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            logger.warning("NSE cookie warm-up failed: %s", exc)
        self._session = sess
        return sess

    @staticmethod
    def _classify(subject: str) -> EventType:
        s = (subject or "").lower()
        for kw, et in _KEYWORD_TYPE:
            if kw in s:
                return et
        return EventType.EXCHANGE_DISCLOSURE

    def fetch(self, symbols: Optional[List[str]] = None) -> List[MarketEvent]:
        sess = self._ensure_session()
        if sess is None:
            return []
        try:
            resp = sess.get(_ANN_URL, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("NSE announcements fetch failed: %s", exc)
            return []

        wanted = {s.upper() for s in symbols} if symbols else None
        out: List[MarketEvent] = []
        rows = data if isinstance(data, list) else data.get("data", [])
        for row in rows:
            symbol = str(row.get("symbol", "")).upper()
            if wanted and symbol not in wanted:
                continue
            subject = row.get("subject") or row.get("desc") or ""
            when = row.get("an_dt") or row.get("dt") or ""
            try:
                event_time = datetime.fromisoformat(str(when).replace("Z", ""))
            except (ValueError, TypeError):
                event_time = datetime.now()
            out.append(MarketEvent(
                event_id=f"nse-{symbol}-{when}-{hash(subject) & 0xffff:x}",
                source="nse",
                company_name=row.get("sm_name", symbol),
                symbol=symbol,
                sector=row.get("industry", "other") or "other",
                event_type=self._classify(subject),
                headline=str(subject)[:240],
                event_time=event_time,
                raw_payload=row,
            ))
        logger.info("NSE connector normalised %d announcements.", len(out))
        return out

    def healthy(self) -> bool:
        return self._ensure_session() is not None
