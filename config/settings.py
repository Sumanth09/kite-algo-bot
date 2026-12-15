"""Typed configuration loader.

Merges three sources, in increasing priority:
  1. ``config/config.yaml``     (committed defaults)
  2. environment variables      (secrets + deploy overrides via .env)
  3. explicit CLI overrides

Live trading is deliberately hard to switch on: it requires BOTH
``mode: live`` in YAML *and* ``ALLOW_LIVE=true`` in the environment. Missing
either one downgrades to paper and logs a loud warning.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

import yaml
from dotenv import load_dotenv

from utils.logger import get_logger
from utils.types import Mode, ProductType

logger = get_logger("config")

_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_CONFIG = _ROOT / "config" / "config.yaml"

load_dotenv(_ROOT / ".env")


@dataclass
class RiskConfig:
    max_risk_per_trade_pct: float = 0.5      # % of capital risked per trade
    max_daily_loss_pct: float = 3.0
    max_drawdown_pct: float = 6.0            # kill switch
    max_open_positions: int = 4
    max_exposure_per_theme_pct: float = 40.0
    max_capital_deployed_pct: float = 80.0
    max_consecutive_losses: int = 3
    max_slippage_pct: float = 0.3
    min_risk_reward: float = 1.5
    no_averaging_down: bool = True


@dataclass
class ExecutionConfig:
    product: ProductType = ProductType.MIS
    use_slm_for_stops: bool = True           # SL-M protective orders
    entry_order_type: str = "LIMIT"          # avoid naked MARKET entries
    limit_offset_pct: float = 0.05           # marketable-limit buffer
    max_orders_per_second: float = 3.0       # broker throttle
    max_orders_per_day: int = 200            # Zerodha-friendly ceiling
    order_retry: int = 3


@dataclass
class SessionConfig:
    no_new_trades_after: str = "14:45"       # HH:MM IST
    square_off_time: str = "15:15"
    avoid_first_minutes: int = 5             # skip opening auction noise
    expiry_day_caution: bool = True


@dataclass
class SwingConfig:
    """Swing-trading style overrides (multi-day holds, delivery product)."""

    bar_interval: str = "day"                # daily candles
    product: ProductType = ProductType.CNC   # delivery, carries overnight
    max_hold_days: int = 15                  # time stop in trading days
    trail_trigger_r: float = 1.0             # start trailing after +1R
    trail_give_back_r: float = 1.0           # trail 1R behind the extreme


@dataclass
class ScoringConfig:
    min_score_to_trade: float = 65.0         # 0..100 threshold
    weights: Dict[str, float] = field(default_factory=dict)


@dataclass
class EventConfig:
    """Event-intelligence layer configuration."""

    enabled: bool = True
    sources: List[str] = field(default_factory=lambda: ["csv", "synthetic"])  # + "nse"
    csv_path: str = "data/events/events.csv"
    horizon_minutes: int = 1440              # look-ahead/behind window
    severity_floor: float = 60.0             # min severity to trigger blackout
    relevance_floor: float = 60.0
    pre_blackout_minutes: Dict[str, int] = field(default_factory=dict)
    post_blackout_minutes: Dict[str, int] = field(default_factory=dict)
    event_driven_strategies: List[str] = field(default_factory=list)
    refresh_seconds: int = 300               # live connector poll interval


@dataclass
class IntermarketConfig:
    """Cross-market intelligence layer configuration."""

    enabled: bool = True
    lookback: int = 60
    contradiction_threshold: float = 25.0    # intermarket_score <= this -> veto
    drivers: List[str] = field(default_factory=list)   # empty = use defaults
    # Optional: canonical driver -> Upstox instrument_key for live data.
    upstox_symbol_map: Dict[str, str] = field(default_factory=dict)


@dataclass
class DecisionConfig:
    """Final composite-decision configuration."""

    min_final_score: float = 60.0
    weights: Dict[str, float] = field(default_factory=dict)
    block_on_event_blackout: bool = True
    block_on_contradictory_intermarket: bool = True
    block_event_risk_level: str = "high"
    event_risk_block_enabled: bool = True


@dataclass
class AppConfig:
    mode: Mode = Mode.PAPER
    style: str = "intraday"                   # intraday | swing
    intraday: bool = True                     # derived from style (see _apply_style)
    capital: float = 100_000.0
    universe: List[str] = field(default_factory=list)
    universe_preset: str = ""                 # e.g. "nifty100"; expands universe
    index_symbols: List[str] = field(default_factory=lambda: ["NIFTY 50", "NIFTY BANK"])
    bar_interval: str = "minute"             # Upstox historical interval
    strategies: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    swing: SwingConfig = field(default_factory=SwingConfig)
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    events: EventConfig = field(default_factory=EventConfig)
    intermarket: IntermarketConfig = field(default_factory=IntermarketConfig)
    decision: DecisionConfig = field(default_factory=DecisionConfig)
    log_level: str = "INFO"

    # Secrets (env only — never persisted to YAML)
    upstox_api_key: str = ""
    upstox_api_secret: str = ""
    upstox_redirect_uri: str = ""
    upstox_access_token: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    allow_live: bool = False


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        logger.warning("Config file %s not found; using built-in defaults.", path)
        return {}
    with path.open() as fh:
        return yaml.safe_load(fh) or {}


def load_config(path: Path | str | None = None, cli_overrides: Dict[str, Any] | None = None) -> AppConfig:
    """Build the immutable-ish AppConfig from YAML + env + CLI."""
    raw = _load_yaml(Path(path) if path else _DEFAULT_CONFIG)
    cli_overrides = cli_overrides or {}

    cfg = AppConfig()
    cfg.mode = Mode(cli_overrides.get("mode", raw.get("mode", cfg.mode.value)))
    cfg.style = str(cli_overrides.get("style", raw.get("style", cfg.style))).lower()
    cfg.capital = float(raw.get("capital", cfg.capital))
    # Universe can be an explicit list OR a preset name (nifty50/nifty100/...).
    # An explicit ``universe_preset`` (config or CLI) always wins.
    from data.universe import resolve_universe
    preset = cli_overrides.get("universe_preset", raw.get("universe_preset", ""))
    uni_raw = raw.get("universe", cfg.universe)
    if preset:
        cfg.universe_preset = str(preset)
        cfg.universe = resolve_universe(preset)
    elif isinstance(uni_raw, str):
        cfg.universe_preset = uni_raw
        cfg.universe = resolve_universe(uni_raw)
    else:
        cfg.universe = list(uni_raw)
    cfg.index_symbols = list(raw.get("index_symbols", cfg.index_symbols))
    cfg.bar_interval = raw.get("bar_interval", cfg.bar_interval)
    cfg.strategies = raw.get("strategies", {})
    cfg.log_level = raw.get("log_level", cfg.log_level)

    cfg.risk = RiskConfig(**{**RiskConfig().__dict__, **raw.get("risk", {})})
    exec_raw = dict(raw.get("execution", {}))
    if "product" in exec_raw:
        exec_raw["product"] = ProductType(exec_raw["product"])
    cfg.execution = ExecutionConfig(**{**ExecutionConfig().__dict__, **exec_raw})
    cfg.session = SessionConfig(**{**SessionConfig().__dict__, **raw.get("session", {})})
    swing_raw = dict(raw.get("swing", {}))
    if "product" in swing_raw:
        swing_raw["product"] = ProductType(swing_raw["product"])
    cfg.swing = SwingConfig(**{**SwingConfig().__dict__, **swing_raw})
    scoring_raw = raw.get("scoring", {})
    cfg.scoring = ScoringConfig(
        min_score_to_trade=float(scoring_raw.get("min_score_to_trade", 65.0)),
        weights=scoring_raw.get("weights", {}),
    )

    cfg.events = EventConfig(**{**EventConfig().__dict__, **raw.get("events", {})})
    cfg.intermarket = IntermarketConfig(
        **{**IntermarketConfig().__dict__, **raw.get("intermarket", {})}
    )
    cfg.decision = DecisionConfig(**{**DecisionConfig().__dict__, **raw.get("decision", {})})

    # --- Secrets from environment only ---
    cfg.upstox_api_key = os.getenv("UPSTOX_API_KEY", "")
    cfg.upstox_api_secret = os.getenv("UPSTOX_API_SECRET", "")
    cfg.upstox_redirect_uri = os.getenv("UPSTOX_REDIRECT_URI", "")
    cfg.upstox_access_token = os.getenv("UPSTOX_ACCESS_TOKEN", "")
    cfg.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    cfg.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    cfg.allow_live = os.getenv("ALLOW_LIVE", "false").strip().lower() == "true"

    _apply_style(cfg)
    _enforce_live_guard(cfg)
    return cfg


def _apply_style(cfg: AppConfig) -> None:
    """Derive product/interval/intraday flags from the selected trading style.

    Swing = multi-day holds on daily bars via CNC (delivery); positions carry
    overnight and there is no intraday square-off. Intraday keeps the original
    MIS behaviour untouched.
    """
    if cfg.style == "swing":
        cfg.intraday = False
        cfg.bar_interval = cfg.swing.bar_interval
        cfg.execution.product = cfg.swing.product
        logger.info("Style=SWING: daily bars, product=%s, overnight holds up to %d days.",
                    cfg.execution.product.value, cfg.swing.max_hold_days)
    else:
        cfg.style = "intraday"
        cfg.intraday = True


def _enforce_live_guard(cfg: AppConfig) -> None:
    """Live mode requires an explicit env flag AND real credentials."""
    if cfg.mode is not Mode.LIVE:
        return
    if not cfg.allow_live:
        logger.error(
            "mode=live but ALLOW_LIVE is not 'true' — refusing to arm live "
            "trading. Downgrading to PAPER."
        )
        cfg.mode = Mode.PAPER
        return
    if not (cfg.upstox_api_key and cfg.upstox_access_token):
        logger.error(
            "mode=live but Upstox credentials are missing. Downgrading to PAPER."
        )
        cfg.mode = Mode.PAPER
        return
    logger.warning("*** LIVE TRADING ARMED — real orders will be placed. ***")
