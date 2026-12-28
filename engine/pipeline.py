"""The shared decision pipeline: signal -> score -> risk -> order.

This is the heart of the system and is deliberately broker-agnostic and
time-source-agnostic, so the *exact same* logic runs in backtest, paper and
live. It enforces the master safety rule: an order is placed ONLY when every
gate passes; otherwise the setup is skipped and the reason is journalled.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from analytics.charges import ChargesModel
from analytics.journal import TradeJournal
from config.settings import AppConfig
from data.instruments import InstrumentMaster
from execution.execution_engine import ExecutionEngine
from execution.position_manager import PositionManager
from risk.risk_manager import RiskManager
from signals.decision import DecisionEngine
from signals.scoring import SignalScorer
from strategies.base import Strategy, StrategyContext
from utils.logger import get_logger
from utils.types import ExitReason, Position, Signal, StrategyDecision, Trade

logger = get_logger("pipeline")
MIN_EXPECTED_NET_PROFIT = 150.0  # INR, after estimated round-trip charges and paper slippage


class TradingPipeline:
    def __init__(
        self,
        cfg: AppConfig,
        strategies: List[Strategy],
        scorer: SignalScorer,
        risk: RiskManager,
        execution: ExecutionEngine,
        positions: PositionManager,
        instruments: InstrumentMaster,
        journal: TradeJournal,
        charges: Optional[ChargesModel] = None,
        notifier=None,
        *,
        event_intel=None,
        event_scorer=None,
        intermarket=None,
        context_engine=None,
        decision_engine: Optional[DecisionEngine] = None,
        event_store=None,
    ):
        self.cfg = cfg
        self.strategies = strategies
        self.scorer = scorer
        self.risk = risk
        self.execution = execution
        self.positions = positions
        self.instruments = instruments
        self.journal = journal
        self.charges = charges or ChargesModel()
        self.notifier = notifier
        self.trades: List[Trade] = []

        # Intelligence layer (all optional — absence == legacy technical-only path).
        self.event_intel = event_intel
        self.event_scorer = event_scorer
        self.intermarket = intermarket
        self.context_engine = context_engine
        self.decision_engine = decision_engine
        self.event_store = event_store
        self.intelligence_on = decision_engine is not None
        self._strat_by_name = {s.name: s for s in strategies}
        self.strategy_diagnostics = {s.name: dict(bars_checked=0, no_signal=0, signals_generated=0, signals_allowed=0, signals_blocked=0, risk_rejections=0, entries_filled=0, errors=0) for s in strategies}
        self.runtime_diagnostics = dict(bars_received=0, symbols_evaluated=0, time_blocked=0, kill_switch_blocked=0, feed_blocked=0, position_blocked=0, cooldown_blocked=0, last_bar_at=None, last_symbol=None)
        self._cooldown_cache_date = None
        self._cooldown_cache_signature = None
        self._cooldown_symbols = set()
        self._active_cache_date = None
        self._active_cache_signature = None
        self._active_symbols = set()
        self._daily_pnl_cache_date = None
        self._daily_pnl_cache_signature = None
        self._daily_pnl_cache_value = 0.0

    def _daily_realized_net_pnl(self, now: datetime) -> float:
        """Net realized P&L across all paper sessions today, respecting a reset marker.

        Order-journal timestamps are written by the UTC host clock. The append-only
        CLOSE event carries net P&L, so this guard survives a paper-session restart.
        """
        day = now.strftime("%Y%m%d")
        log_dir = Path(__file__).resolve().parent.parent / "logs"
        files = sorted(log_dir.glob(f"orders_{day}_*.jsonl"))
        signature = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        if day == self._daily_pnl_cache_date and signature == self._daily_pnl_cache_signature:
            return self._daily_pnl_cache_value

        reset_epoch = 0.0
        marker = log_dir / f"paper_reset_{day}.json"
        try:
            if marker.exists():
                reset_epoch = float(json.loads(marker.read_text()).get("reset_epoch", 0) or 0)
        except (OSError, ValueError, TypeError):
            logger.exception("Unable to read daily paper reset marker %s", marker)

        total = 0.0
        for path in files:
            try:
                with path.open() as fh:
                    for line in fh:
                        try:
                            event = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if event.get("action") != "CLOSE":
                            continue
                        try:
                            event_dt = datetime.fromisoformat(str(event.get("ts") or ""))
                            if event_dt.tzinfo is None:
                                event_dt = event_dt.replace(tzinfo=timezone.utc)
                            if event_dt.strftime("%Y%m%d") != day:
                                continue
                            if reset_epoch and event_dt.timestamp() < reset_epoch:
                                continue
                            total += float(event.get("net_pnl", event.get("pnl", 0)) or 0)
                        except (TypeError, ValueError, OverflowError):
                            continue
            except OSError:
                logger.exception("Unable to read daily paper P&L journal %s", path)

        self._daily_pnl_cache_date = day
        self._daily_pnl_cache_signature = signature
        self._daily_pnl_cache_value = round(total, 2)
        return self._daily_pnl_cache_value

    def _daily_cooldown_symbols(self, now: datetime) -> set:
        """Symbols stopped out or forcibly closed by a kill switch today.

        Read all run journals so the block survives engine restarts and applies
        across strategies. Ordinary target/time/manual/square-off exits do not
        trigger the cooldown.
        """
        day = now.strftime("%Y%m%d")
        log_dir = Path(__file__).resolve().parent.parent / "logs"
        files = sorted(log_dir.glob(f"orders_{day}_*.jsonl"))
        signature = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        if day == self._cooldown_cache_date and signature == self._cooldown_cache_signature:
            return self._cooldown_symbols

        open_symbols = set()
        blocked = set()
        trigger_reasons = {"stop_loss", "trailing_stop", "kill_switch"}
        for path in files:
            try:
                with path.open() as fh:
                    for line in fh:
                        try:
                            event = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        symbol = str(event.get("symbol", "")).upper()
                        if not symbol:
                            continue
                        if event.get("action") == "OPEN":
                            open_symbols.add(symbol)
                        elif event.get("action") == "CLOSE":
                            open_symbols.discard(symbol)
                            if event.get("reason") in trigger_reasons:
                                blocked.add(symbol)
            except OSError as exc:
                logger.warning("Could not read daily cooldown journal %s: %s", path, exc)
        self._cooldown_cache_date = day
        self._cooldown_cache_signature = signature
        self._cooldown_symbols = blocked
        return blocked

    def _daily_kill_switch_triggered(self, now: datetime) -> bool:
        """Persist a daily global halt across process restarts; honor an explicit reset marker."""
        day = now.strftime("%Y%m%d")
        log_dir = Path(__file__).resolve().parent.parent / "logs"
        marker = log_dir / f"paper_reset_{day}.json"
        reset_epoch = 0.0
        try:
            if marker.exists():
                reset_epoch = float(json.loads(marker.read_text()).get("reset_epoch", 0) or 0)
        except (OSError, ValueError, TypeError):
            logger.exception("Unable to read daily paper reset marker %s", marker)
        for path in sorted(log_dir.glob(f"orders_{day}_*.jsonl")):
            try:
                with path.open() as fh:
                    for line in fh:
                        try:
                            event = json.loads(line)
                            stamp = datetime.fromisoformat(str(event.get("ts") or ""))
                            if stamp.tzinfo is None:
                                stamp = stamp.replace(tzinfo=timezone.utc)
                            if stamp.timestamp() < reset_epoch:
                                continue
                            if event.get("action") == "KILL_SWITCH":
                                return True
                        except (json.JSONDecodeError, TypeError, ValueError, OverflowError):
                            continue
            except OSError:
                logger.warning("Could not read kill-switch journal %s", path)
        return False

    def _daily_active_symbols(self, now: datetime) -> set:
        """Find symbols still open in ANY paper run today.

        This prevents a restarted/overlapping paper session from opening a
        second position while an earlier run still has an unmatched OPEN event.
        Events are replayed in timestamp order across all run journals.
        """
        day = now.strftime("%Y%m%d")
        log_dir = Path(__file__).resolve().parent.parent / "logs"
        files = sorted(log_dir.glob(f"orders_{day}_*.jsonl"))
        signature = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files)
        if day == self._active_cache_date and signature == self._active_cache_signature:
            return self._active_symbols

        active = set()
        for path in files:
            # Each journal belongs to one session. Reconcile OPEN/CLOSE events
            # within that session first, then union the still-open symbols. A
            # close in a newer run must never erase an older run's open position.
            run_open = set()
            try:
                with path.open() as fh:
                    for line in fh:
                        try:
                            event = json.loads(line)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        action = event.get("action")
                        symbol = str(event.get("symbol", "")).upper()
                        if not symbol:
                            continue
                        if action == "OPEN":
                            run_open.add(symbol)
                        elif action == "CLOSE":
                            run_open.discard(symbol)
            except OSError as exc:
                logger.warning("Could not read active-position journal %s: %s", path, exc)
            active.update(run_open)
        self._active_cache_date = day
        self._active_cache_signature = signature
        self._active_symbols = active
        return active

    def attach_intelligence(self, bundle) -> None:
        """Wire an IntelligenceBundle into an already-constructed pipeline."""
        self.event_intel = bundle.event_intel
        self.event_scorer = bundle.event_scorer
        self.intermarket = bundle.intermarket
        self.context_engine = bundle.context_engine
        self.decision_engine = bundle.decision_engine
        self.event_store = bundle.event_store
        self.intelligence_on = bundle.decision_engine is not None

    # ------------------------------------------------------------------
    def on_bar(self, symbol: str, ctx: StrategyContext, available_margin: float,
               api_healthy: bool = True, feed_healthy: bool = True) -> None:
        """Evaluate one symbol on a freshly-closed bar."""
        self.runtime_diagnostics["bars_received"] += 1
        self.runtime_diagnostics["symbols_evaluated"] += 1
        self.runtime_diagnostics["last_bar_at"] = ctx.now.isoformat(timespec="seconds")
        self.runtime_diagnostics["last_symbol"] = symbol
        self.positions.on_bar_close(symbol)

        # 1) Manage the existing position first (protective exits take priority).
        self._manage_open(symbol, ctx.price, ctx.now, ctx)

        # 2) Global kill switches.
        open_pnl = self.positions.total_unrealized({symbol: ctx.price})
        if self.cfg.intraday and getattr(getattr(self.cfg, "mode", None), "value", getattr(self.cfg, "mode", None)) == "paper" and self._daily_kill_switch_triggered(ctx.now):
            halt = self.risk._halt("persistent daily kill-switch already triggered")
        else:
            halt = self.risk.check_kill_switches(open_pnl, api_healthy)
        if halt:
            if not getattr(self, "_kill_switch_journaled", False):
                self.journal.record_order({"action": "KILL_SWITCH", "symbol": symbol, "reason": str(halt)})
                self._kill_switch_journaled = True
            self.runtime_diagnostics["kill_switch_blocked"] += 1
            return
        # Session-local RiskManager state resets on a restart; enforce the daily
        # net-loss cap against the append-only ledger across every paper session.
        if self.cfg.intraday:
            daily_net = self._daily_realized_net_pnl(ctx.now)
            daily_limit = self.risk.state.starting_capital * self.risk.rk.max_daily_loss_pct / 100.0
            if daily_net <= -daily_limit:
                halt = self.risk._halt(
                    f"Cross-session daily net loss ₹{abs(daily_net):.2f} >= ₹{daily_limit:.2f}"
                )
                self.runtime_diagnostics["kill_switch_blocked"] += 1
                return
        if not feed_healthy:
            self.runtime_diagnostics["feed_blocked"] = self.runtime_diagnostics.get("feed_blocked", 0) + 1
            return  # preserve positions; never open a trade on stale market data

        # 3) Session-time gate for *new* entries.
        if not self.risk.can_open_new(ctx.now):
            self.runtime_diagnostics["time_blocked"] += 1
            return
        if self.positions.has(symbol):
            self.runtime_diagnostics["position_blocked"] += 1
            return  # one position per symbol (no averaging/pyramiding)
        if symbol.upper() in self._daily_active_symbols(ctx.now):
            self.runtime_diagnostics["position_blocked"] += 1
            self.journal.record_skip(
                symbol, "cross_session_position_guard",
                "blocked: an earlier paper session has an unmatched open position in this symbol",
            )
            logger.warning("Blocked %s: an earlier paper session still has an open position.", symbol)
            return
        if symbol.upper() in self._daily_cooldown_symbols(ctx.now):
            self.runtime_diagnostics["cooldown_blocked"] += 1
            self.journal.record_skip(
                symbol, "symbol_cooldown",
                "blocked for the rest of the trading day after stop-loss/trailing-stop/kill-switch exit",
            )
            return

        # 4) Attach the market context + active events so strategies AND the
        #    decision engine see the same synthesized picture (built once/bar).
        self._attach_context(symbol, ctx)

        # 5) Evaluate every strategy through the full decision funnel and keep
        #    the highest-scoring *allowed* candidate.
        best: Optional[Signal] = None
        best_score = -1.0
        for strat in self.strategies:
            if not strat.enabled_now(ctx):
                continue
            stats = self.strategy_diagnostics[strat.name]
            stats["bars_checked"] += 1
            try:
                sig = strat.generate_signal(ctx)
            except Exception as exc:  # noqa: BLE001 - one bad strat must not kill the loop
                stats["errors"] += 1
                logger.exception("Strategy %s failed on %s: %s", strat.name, symbol, exc)
                continue
            if sig is None:
                stats["no_signal"] += 1
                continue
            stats["signals_generated"] += 1

            decision = self._evaluate(strat, sig, ctx)
            self._log_decision(decision)
            if not decision.trade_allowed:
                stats["signals_blocked"] += 1
                self.journal.record_skip(
                    symbol, strat.name, "; ".join(decision.rejection_reasons),
                    decision.final_signal_score,
                )
                continue
            stats["signals_allowed"] += 1
            if decision.final_signal_score > best_score:
                best, best_score = sig, decision.final_signal_score

        if best is None:
            return

        self._try_open(best, available_margin, api_healthy)

    # ------------------------------------------------------------------
    def _attach_context(self, symbol: str, ctx: StrategyContext) -> None:
        """Build market context + active events and attach to the ctx once/bar."""
        ctx.meta["paper_mode"] = getattr(getattr(self.cfg, "mode", None), "value", getattr(self.cfg, "mode", None)) == "paper"
        if self.context_engine is not None:
            try:
                ctx.market_context = self.context_engine.build(ctx.now, ctx.index_frames)
            except Exception as exc:  # noqa: BLE001
                logger.warning("context build failed: %s", exc)
        if self.event_intel is not None and self.cfg.events.enabled:
            try:
                ctx.events = self.event_intel.get_active_events(symbol, ctx.now)
            except Exception as exc:  # noqa: BLE001
                logger.warning("event fetch failed for %s: %s", symbol, exc)
                ctx.events = []

    def scan_symbol(self, symbol: str, ctx: StrategyContext) -> List[StrategyDecision]:
        """Evaluate all strategies for one symbol WITHOUT placing/logging orders.

        This is the screener's workhorse: it returns the full StrategyDecision for
        every strategy that produced a signal (allowed or blocked), so callers can
        rank the best opportunities across a whole universe. Pure read: no orders,
        no journal writes, no feature persistence.
        """
        self._attach_context(symbol, ctx)
        out: List[StrategyDecision] = []
        for strat in self.strategies:
            if not strat.enabled_now(ctx):
                continue
            try:
                sig = strat.generate_signal(ctx)
            except Exception as exc:  # noqa: BLE001
                logger.debug("scan: %s failed on %s: %s", strat.name, symbol, exc)
                continue
            if sig is None:
                continue
            out.append(self._evaluate(strat, sig, ctx, persist=False))
        return out

    def _evaluate(self, strat: Strategy, sig: Signal, ctx: StrategyContext,
                  persist: bool = True) -> StrategyDecision:
        """Run technical + event + intermarket scoring -> composite decision.

        Cash-equity paper mode is long-only: SELL signals are rejected as new
        entries. SELL remains valid only as the closing side of an existing BUY.
        """
        if sig.side.value == "BUY" and not (sig.stop_loss < sig.entry_price < sig.target):
            return StrategyDecision(strategy_name=strat.name, symbol=sig.symbol, base_signal=sig.side,
                final_signal_score=0.0, trade_allowed=False,
                rejection_reasons=["invalid BUY geometry: stop_loss < entry_price < target required"], signal=sig)
        if sig.side.value == "SELL":
            return StrategyDecision(
                strategy_name=strat.name, symbol=sig.symbol, base_signal=sig.side,
                final_signal_score=0.0, trade_allowed=False,
                rejection_reasons=["long-only mode: short-selling is disabled; SELL entry blocked"],
                signal=sig,
            )

        # Momentum/breakout entries need neutral alignment; VWAP pullbacks
        # also need a floor after weak pullbacks passed during bearish sessions.
        if strat.name in {"breakout", "orb", "gap_and_go", "vwap_pullback"} and ctx.market_context is not None:
            default_regime_floor = 40.0 if strat.name == "vwap_pullback" else 50.0
            min_regime = float(strat._p("min_market_regime_score", default_regime_floor))
            regime_score = float(ctx.market_context.regime_score(sig.side, sig.symbol))
            if regime_score < min_regime:
                return StrategyDecision(
                    strategy_name=strat.name, symbol=sig.symbol, base_signal=sig.side,
                    final_signal_score=0.0, trade_allowed=False,
                    rejection_reasons=[
                        f"market regime alignment {regime_score:.1f} < {min_regime:.1f}; momentum entry blocked"
                    ],
                    signal=sig,
                )

        if sig.side.value == "BUY" and self.cfg.intraday and getattr(getattr(self.cfg, "mode", None), "value", getattr(self.cfg, "mode", None)) == "paper" and strat.name in {"atr_trend","breakout","orb","vwap_pullback","index_trend","gap_and_go"}:
            from strategies.quality import long_entry_quality
            index_df = ctx.index_frame("NIFTY 50") if hasattr(ctx,"index_frame") else None
            reference = sig.meta.get("level",sig.meta.get("ema",sig.entry_price))
            atr_value = sig.meta.get("atr",ctx.meta.get("atr",0.0) if hasattr(ctx,"meta") else 0.0)
            ok, reason, detail = long_entry_quality(ctx.df if hasattr(ctx,"df") else None,index_df,
                sig.entry_price,reference,atr_value,pullback=(strat.name in {"atr_trend","vwap_pullback"} or bool(sig.features.get("pullback",False))))
            if not ok:
                return StrategyDecision(strategy_name=strat.name,symbol=sig.symbol,base_signal=sig.side,
                    final_signal_score=0.0,trade_allowed=False,
                    rejection_reasons=[f"strategy quality guard: {reason} ({detail})"],signal=sig)

        technical = self.scorer.score(sig)

        # Legacy path: no intelligence wired -> technical-only decision.
        if not self.intelligence_on:
            return StrategyDecision(
                strategy_name=strat.name, symbol=sig.symbol, base_signal=sig.side,
                final_signal_score=sig.score, trade_allowed=technical.passed,
                rejection_reasons=[] if technical.passed else [technical.reason],
                signal=sig,
            )

        event_result = None
        if self.event_scorer is not None and self.cfg.events.enabled:
            event_result = self.event_scorer.score(sig.side, strat.name, ctx.events, ctx.now)

        intermarket_result = None
        if self.intermarket is not None and self.cfg.intermarket.enabled:
            intermarket_result = self.intermarket.analyze(
                sig.symbol, sig.side, ctx.now, symbol_df=ctx.df
            )

        decision = self.decision_engine.decide(
            sig, technical, event_result, intermarket_result, ctx.market_context,
            use_events=strat.use_events(), use_intermarket=strat.use_intermarket(),
        )

        # Persist event-derived features for audit/backtest reproducibility.
        if persist and self.event_store is not None and event_result is not None:
            self.event_store.record_feature({
                "symbol": sig.symbol, "strategy": strat.name, "now": ctx.now.isoformat(),
                "event_score": event_result.score, "blackout": event_result.blackout,
                "aligned_bias": event_result.aligned_bias,
                "events_considered": event_result.events_considered,
            })
        return decision

    def _log_decision(self, decision: StrategyDecision) -> None:
        """Audit line: why a trade was allowed or blocked (requirement 6)."""
        self.journal.record_decision(decision.to_log())
        verdict = "ALLOW" if decision.trade_allowed else "BLOCK"
        logger.info(
            "%s %s/%s final=%.1f [tech=%.0f ev=%.0f xm=%.0f liq=%.0f reg=%.0f risk=%.0f]%s",
            verdict, decision.symbol, decision.strategy_name, decision.final_signal_score,
            decision.scores.technical, decision.scores.event, decision.scores.intermarket,
            decision.scores.liquidity, decision.scores.regime, decision.scores.risk,
            (" :: " + "; ".join(decision.rejection_reasons)) if decision.rejection_reasons else "",
        )

    # ------------------------------------------------------------------
    def _try_open(self, signal: Signal, available_margin: float, api_healthy: bool) -> None:
        lot = self.instruments.lot_size(signal.symbol)
        decision = self.risk.evaluate(
            signal,
            self.positions.open_positions(),
            available_margin,
            lot_size=lot,
            now=signal.timestamp,
        )
        stats = self.strategy_diagnostics[signal.strategy]
        if not decision.approved:
            stats["risk_rejections"] += 1
            self.journal.record_skip(signal.symbol, signal.strategy, decision.reason, signal.score)
            return

        # Reject uneconomic intraday trades before placing a paper order. Include
        # both-leg charges and the paper broker's configured slippage estimate.
        if self.cfg.intraday and getattr(getattr(self.cfg, "mode", None), "value", getattr(self.cfg, "mode", None)) == "paper":
            expected_gross = abs(signal.target - signal.entry_price) * decision.quantity
            estimated_charges = self.charges.round_trip(
                signal.entry_price, signal.target, decision.quantity,
                self.cfg.execution.product,
            )
            slippage_fraction = float(getattr(self.execution.broker, "_slippage_pct", 0.0) or 0.0)
            estimated_slippage = (abs(signal.entry_price) + abs(signal.target)) * decision.quantity * slippage_fraction
            friction = estimated_charges + estimated_slippage
            expected_net = expected_gross - friction
            from strategies.quality import gross_target_covers_friction
            if not gross_target_covers_friction(expected_gross, friction):
                stats["risk_rejections"] += 1
                self.journal.record_skip(signal.symbol, signal.strategy,
                    f"expected net profit blocked: planned gross target ₹{expected_gross:.2f} is below 3x charges/slippage ₹{friction:.2f}", signal.score)
                return
            if expected_net < MIN_EXPECTED_NET_PROFIT:
                stats["risk_rejections"] += 1
                self.journal.record_skip(
                    signal.symbol, signal.strategy,
                    f"expected net profit ₹{expected_net:.2f} after charges/slippage is below ₹{MIN_EXPECTED_NET_PROFIT:.2f}",
                    signal.score,
                )
                return

        signal.quantity = decision.quantity
        pos = self.execution.open_position(signal, decision.quantity)
        if pos is None:
            self.journal.record_rejection(signal.symbol, "entry not filled",
                                          {"strategy": signal.strategy})
            return

        self.positions.add(pos)
        stats["entries_filled"] += 1
        self.risk.record_fill()
        self.journal.record_order({
            "action": "OPEN", "symbol": pos.symbol, "side": pos.side.value,
            "qty": pos.quantity, "price": pos.entry_price, "sl": pos.stop_loss,
            "target": pos.target, "strategy": pos.strategy, "score": signal.score,
        })
        if self.notifier:
            self.notifier.send(
                f"OPEN {pos.side.value} {pos.symbol} x{pos.quantity} @ {pos.entry_price:.2f} "
                f"SL {pos.stop_loss:.2f} TGT {pos.target:.2f} ({pos.strategy}, {signal.score:.0f})"
            )

    # ------------------------------------------------------------------
    def _manage_open(self, symbol: str, price: float, now: datetime,
                     ctx: Optional[StrategyContext] = None) -> None:
        pos = self.positions.get(symbol)
        if pos is None or not pos.is_open:
            return

        atr_val = None
        if ctx is not None and "atr" in ctx.meta:
            atr_val = ctx.meta.get("atr")

        prev_stop = pos.effective_stop
        reason = self.positions.evaluate_exit(pos, price, now, atr=atr_val)

        # If trailing tightened the stop, push the modification to the broker.
        if reason is None and pos.effective_stop != prev_stop:
            self.execution.update_stop(pos, pos.effective_stop)
            return

        if reason is None:
            return

        closed = self.execution.flatten(pos, reason, price=price, now=now)
        self._book(closed)

    def _book(self, pos: Position) -> None:
        gross = pos.realized_pnl()
        charges = self.charges.round_trip(pos.entry_price, pos.exit_price,
                                          pos.quantity, pos.product)
        trade = Trade(
            symbol=pos.symbol, side=pos.side, strategy=pos.strategy,
            quantity=pos.quantity, entry_price=pos.entry_price,
            exit_price=pos.exit_price, entry_time=pos.entry_time,
            exit_time=pos.exit_time, stop_loss=pos.stop_loss, target=pos.target,
            exit_reason=pos.exit_reason, score=pos.score, pnl=gross, charges=charges,
        )
        self.trades.append(trade)
        self.journal.record_trade(trade)
        self.risk.record_trade_result(trade.net_pnl)
        self.positions.remove(pos.symbol)
        self.journal.record_order({
            "action": "CLOSE", "symbol": pos.symbol, "side": pos.side.value,
            "qty": pos.quantity, "strategy": pos.strategy,
            "entry": pos.entry_price, "entry_time": pos.entry_time.isoformat(),
            "price": pos.exit_price, "reason": pos.exit_reason.value,
            "gross_pnl": round(gross, 2), "charges_est": round(charges, 2),
            "pnl": round(trade.net_pnl, 2), "net_pnl": round(trade.net_pnl, 2),
        })
        if self.notifier:
            self.notifier.send(
                f"CLOSE {pos.symbol} @ {pos.exit_price:.2f} ({pos.exit_reason.value}) "
                f"net {trade.net_pnl:+.0f}"
            )

    # ------------------------------------------------------------------
    def force_flatten_all(self, prices: Dict[str, float], now: datetime,
                          reason: ExitReason = ExitReason.SQUARE_OFF) -> None:
        """End-of-day / kill-switch square-off of everything."""
        for pos in list(self.positions.open_positions()):
            price = prices.get(pos.symbol, pos.current_price)
            closed = self.execution.flatten(pos, reason, price=price, now=now)
            self._book(closed)
