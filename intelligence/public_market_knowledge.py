"""Public Indian-market discussion research. Community material is unverified and advisory only."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import requests

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "public_market_knowledge.json"
SOURCES = [
    {"name": "TradingQnA public community", "url": "https://tradingqna.com/latest.rss", "kind": "community"},
    {"name": "TradingQnA technical analysis", "url": "https://tradingqna.com/c/technical-analysis/7.rss", "kind": "community"},
    {"name": "r/IndiaAlgoTrading", "url": "https://www.reddit.com/r/IndiaAlgoTrading/.rss", "kind": "community"},
    {"name": "r/IndianStockMarket", "url": "https://www.reddit.com/r/IndianStockMarket/.rss", "kind": "community"},
]
OFFICIAL_REFERENCES = [
    {"name": "SEBI retail algo-trading circular", "url": "https://www.sebi.gov.in/legal/circulars/feb-2025/safer-participation-of-retail-investors-in-algorithmic-trading_91614.html", "lesson": "Maintain traceability, controls and clear risk limits for retail algorithmic trading."},
    {"name": "SEBI investor risk guidance", "url": "https://investor.sebi.gov.in/securities-risks_trade_derivatives.html", "lesson": "Consider market, liquidity and volatility risk; do not assume a setup is tradable just because it produces a signal."},
    {"name": "SEBI derivatives research", "url": "https://www.sebi.gov.in/sebiweb/home/HomeAction.do?doListing=yes&sid=4&smid=109&ssid=81", "lesson": "Use regulator-published evidence when assessing retail derivatives risk."},
]
KEYWORDS = re.compile(r"\b(intraday|algo|algorithm|nifty|banknifty|option|options|f&o|derivative|vwap|breakout|volume|stop.?loss|risk|drawdown|slippage|charges|liquidity|overtrad|revenge|trend|ema|rsi|price action|trading|stock|market|momentum|investing|portfolio|valuation)\b", re.I)
RISK_TERMS = re.compile(r"\b(loss|losing|risk|drawdown|stop.?loss|slippage|charges|liquidity|overtrad|revenge|expiry|theta|iv crush|gap.?down|gap.?up|false breakout|late entry|whipsaw|discipline)\b", re.I)


class PublicTradingKnowledge:
    def __init__(self, path: Path = STORE):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.state = self._load()

    def _load(self):
        try:
            value = json.loads(self.path.read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def status(self):
        with self.lock:
            items = self.state.get("items", [])
            return {
                "enabled": True,
                "mode": "PUBLIC_RESEARCH_ADVISORY_ONLY",
                "last_refresh": self.state.get("last_refresh"),
                "source_count": len(SOURCES) + len(OFFICIAL_REFERENCES),
                "community_items": len(items),
                "sources": [s["name"] for s in SOURCES] + [s["name"] for s in OFFICIAL_REFERENCES],
                "official_lessons": OFFICIAL_REFERENCES,
                "last_errors": self.state.get("last_errors", []),
                "execution_authority": False,
                "note": "Public posts are unverified. They cannot create orders, promote a setup, override hard risk controls, or blacklist a symbol.",
                "recent": items[:12],
            }

    def refresh(self, timeout: int = 12):
        with self.lock:
            previous = self.state.get("last_refresh")
            if previous:
                try:
                    age = datetime.now(timezone.utc) - datetime.fromisoformat(previous)
                    if age < timedelta(minutes=30):
                        snapshot = self.status()
                        snapshot["refresh_skipped"] = "Refresh cooldown: one fetch per 30 minutes."
                        return snapshot
                except (TypeError, ValueError):
                    pass
        found, errors = {}, []
        headers = {"User-Agent": "PaperTradingResearchBot/1.0 (public RSS research; contact: operator)"}
        for source in SOURCES:
            try:
                response = requests.get(source["url"], headers=headers, timeout=timeout)
                response.raise_for_status()
                root = ET.fromstring(response.content)
                entries = root.findall(".//{*}entry") or root.findall(".//item")
                for entry in entries[:35]:
                    def value(*names):
                        wanted = set(names)
                        for node in list(entry):
                            local_name = node.tag.rsplit("}", 1)[-1]
                            if local_name in wanted:
                                if local_name == "link":
                                    return node.attrib.get("href") or (node.text or "").strip()
                                return (node.text or "").strip()
                        return ""
                    title = re.sub(r"\s+", " ", value("title"))[:220]
                    summary = re.sub(r"<[^>]+>", " ", value("summary", "description", "content"))
                    summary = re.sub(r"\s+", " ", summary).strip()[:360]
                    link = value("link")
                    if not title or not KEYWORDS.search(title + " " + summary):
                        continue
                    link_host = urlparse(link).netloc.lower()
                    if link_host and not (link_host.endswith("reddit.com") or link_host.endswith("tradingqna.com")):
                        continue
                    key = link or (source["name"] + "|" + title)
                    found[key] = {
                        "source": source["name"], "title": title, "summary": summary,
                        "url": link, "published": value("published", "updated", "pubDate")[:50],
                        "risk_topic": bool(RISK_TERMS.search(title + " " + summary)),
                        "trust": "unverified_community_claim",
                    }
            except Exception as exc:
                errors.append(source["name"] + ": " + str(exc)[:180])
        with self.lock:
            prior = self.state.get("items", [])
            merged = {x.get("url") or (x.get("source") + "|" + x.get("title")): x for x in prior if isinstance(x, dict)}
            merged.update(found)
            items = sorted(merged.values(), key=lambda x: str(x.get("published") or ""), reverse=True)[:100]
            self.state = {
                "last_refresh": datetime.now(timezone.utc).isoformat(),
                "items": items,
                "last_errors": errors,
                "source_status": {s["name"]: ("ok" if not any(e.startswith(s["name"] + ":") for e in errors) else "error") for s in SOURCES},
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, ensure_ascii=False, separators=(",", ":")))
            tmp.replace(self.path)
            return self.status()

    def gemini_context(self, limit: int = 8, candidate: dict | None = None):
        """Return only public risk discussions that overlap this candidate's setup context."""
        import re
        candidate = candidate or {}
        descriptors = [candidate.get(k, "") for k in (
            "symbol", "sector", "strategy", "market_regime", "setup_type"
        )]
        features = candidate.get("entry_features", {}) or {}
        descriptors.extend(k for k, v in features.items() if v is True)
        descriptor_text = " ".join(str(x) for x in descriptors if x)
        tokens = {x.lower() for x in re.findall(r"[a-zA-Z]{4,}", descriptor_text)}
        symbol = str(candidate.get("symbol", "")).upper()
        with self.lock:
            source_items = [x for x in self.state.get("items", [])
                            if isinstance(x, dict) and x.get("risk_topic")]
        ranked = []
        for item in source_items:
            content = " ".join(str(item.get(k, "")) for k in ("title", "summary")).lower()
            content_tokens = set(re.findall(r"[a-zA-Z]{4,}", content))
            exact_symbol = bool(symbol and re.search(r"\b" + re.escape(symbol.lower()) + r"\b", content))
            overlap = len(tokens & content_tokens)
            if exact_symbol or overlap:
                ranked.append((int(exact_symbol), overlap, item))
        ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
        items = [row[2] for row in ranked[:max(0, min(8, limit))]]
        return {
            "official_risk_principles": [x["lesson"] for x in OFFICIAL_REFERENCES],
            "candidate_context": {"symbol": symbol or None, "strategy": candidate.get("strategy"),
                                  "sector": candidate.get("sector"), "market_regime": candidate.get("market_regime")},
            "matched_discussion_count": len(items),
            "public_discussion_examples": [
                {"source": x.get("source"), "title": x.get("title"), "summary": x.get("summary"),
                 "risk_topic": bool(x.get("risk_topic")), "trust": "unverified; not a signal"}
                for x in items
            ],
            "instruction": "Use only unverified discussions with lexical overlap to this candidate as prompts to inspect possible failure modes; overlap is not proof of relevance or an edge. Ignore claimed profits, tips and directional calls. Do not treat frequency or upvotes as evidence. Never change verdict or score solely because of community content. Validate against this engine's own exact-matched net-of-cost outcomes and live snapshot. Official regulator risk principles are general safeguards, not trade signals.",
            "execution_authority": False,
        }
