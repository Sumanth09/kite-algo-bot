"""Assembles the intelligence layer from config and wires it to a pipeline.

Keeps the construction logic in one place so the backtester and the live/paper
orchestrator build an identical intelligence stack (only the *data sources*
differ). Returns an ``IntelligenceBundle`` whose ``pipeline_kwargs`` plugs
straight into ``TradingPipeline(**kwargs)``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from config.settings import AppConfig
from intelligence.context import MarketContextEngine
from intelligence.events.classifier import enrich as enrich_event
from intelligence.events.connectors.base import EventConnector
from intelligence.events.connectors.csv_connector import CsvEventConnector
from intelligence.events.engine import EventIntelligence
from intelligence.events.scoring import EventScorer
from intelligence.events.store import EventStore
from intelligence.intermarket.analyzer import IntermarketAnalyzer
from intelligence.intermarket.connectors import IntermarketSource
from signals.decision import DecisionConfig, DecisionEngine
from utils.logger import get_logger

logger = get_logger("intel_factory")


@dataclass
class IntelligenceBundle:
    event_intel: Optional[EventIntelligence]
    event_scorer: Optional[EventScorer]
    intermarket: Optional[IntermarketAnalyzer]
    context_engine: Optional[MarketContextEngine]
    decision_engine: DecisionEngine
    event_store: Optional[EventStore]

    @property
    def pipeline_kwargs(self) -> Dict:
        return {
            "event_intel": self.event_intel,
            "event_scorer": self.event_scorer,
            "intermarket": self.intermarket,
            "context_engine": self.context_engine,
            "decision_engine": self.decision_engine,
            "event_store": self.event_store,
        }


def build_intelligence(
    cfg: AppConfig,
    intermarket_source: Optional[IntermarketSource] = None,
    extra_event_connectors: Optional[List[EventConnector]] = None,
    preload_events: Optional[List] = None,
    persist_events: bool = True,
) -> IntelligenceBundle:
    """Construct the full intelligence stack from config.

    Args:
        intermarket_source: driver-data source (frames in backtest, Upstox live).
        extra_event_connectors: e.g. an NSE connector for live disclosures.
        preload_events: events to seed the store with (synthetic/CSV backtest).
        persist_events: write event history/features to disk.
    """
    universe = list(cfg.universe)

    # ---- Decision engine (always present; it's the composite formula) ----
    decision_engine = DecisionEngine(DecisionConfig(
        weights=cfg.decision.weights or {},
        min_final_score=cfg.decision.min_final_score,
        block_on_event_blackout=cfg.decision.block_on_event_blackout,
        block_on_contradictory_intermarket=cfg.decision.block_on_contradictory_intermarket,
        block_event_risk_level=cfg.decision.block_event_risk_level,
        event_risk_block_enabled=cfg.decision.event_risk_block_enabled,
    ))

    # ---- Event intelligence ----
    event_intel: Optional[EventIntelligence] = None
    event_scorer: Optional[EventScorer] = None
    event_store: Optional[EventStore] = None
    if cfg.events.enabled:
        event_store = EventStore(persist=persist_events)
        connectors: List[EventConnector] = []
        if "csv" in cfg.events.sources:
            connectors.append(CsvEventConnector(cfg.events.csv_path))
        if "nse" in cfg.events.sources:
            try:
                from intelligence.events.connectors.nse_connector import NSEAnnouncementConnector
                connectors.append(NSEAnnouncementConnector())
            except Exception as exc:  # noqa: BLE001
                logger.warning("NSE connector unavailable: %s", exc)
        if extra_event_connectors:
            connectors.extend(extra_event_connectors)

        event_intel = EventIntelligence(
            store=event_store, connectors=connectors, universe=universe,
            default_horizon_minutes=cfg.events.horizon_minutes,
        )
        if preload_events:
            # Enrich (severity/relevance/sentiment) exactly like the connector path.
            for ev in preload_events:
                enrich_event(ev, universe)
            event_store.add_many(preload_events)
        # Pull from any static/offline connectors immediately (CSV etc.).
        if connectors:
            event_intel.refresh(universe)

        event_scorer = EventScorer(
            pre_blackout=cfg.events.pre_blackout_minutes or None,
            post_blackout=cfg.events.post_blackout_minutes or None,
            severity_floor=cfg.events.severity_floor,
            relevance_floor=cfg.events.relevance_floor,
            event_driven_strategies=cfg.events.event_driven_strategies,
        )

    # ---- Intermarket ----
    intermarket: Optional[IntermarketAnalyzer] = None
    if cfg.intermarket.enabled and intermarket_source is not None:
        intermarket = IntermarketAnalyzer(
            intermarket_source,
            lookback=cfg.intermarket.lookback,
            contradiction_threshold=cfg.intermarket.contradiction_threshold,
        )

    # ---- Market context engine ----
    context_engine = MarketContextEngine(
        intermarket=intermarket, event_intel=event_intel, universe=universe
    )

    logger.info(
        "Intelligence built: events=%s intermarket=%s context=on decision=on",
        "on" if event_intel else "off", "on" if intermarket else "off",
    )
    return IntelligenceBundle(
        event_intel=event_intel, event_scorer=event_scorer, intermarket=intermarket,
        context_engine=context_engine, decision_engine=decision_engine,
        event_store=event_store,
    )
