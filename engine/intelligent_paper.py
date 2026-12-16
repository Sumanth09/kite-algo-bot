"""Independent, paper-only multi-factor engine sharing the primary read-only candle feed."""
from __future__ import annotations
import json, threading
from datetime import datetime, time
from pathlib import Path
import pandas as pd

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "logs" / "intelligent_paper_state.json"
CAPITAL = 200000.0
MAX_POSITIONS = 5
RISK_FRACTION = 0.0035
MAX_EXPOSURE = 0.60
SLIPPAGE = 0.0005
ROUND_TRIP_COST = 0.0015

class IntelligentPaperEngine:
    """Separate virtual book; no broker/API order method is imported or called."""
    def __init__(self, capital: float = CAPITAL):
        self.capital = float(capital)
        self.lock = threading.RLock()
        self.positions = {}
        self.trades = []
        self.candidates = []
        self.last_bar = {}
        self.last_entry_day = {}
        self.started_at = None
        self.feed_attached = False
        self.last_update = None
        self._load()

    def _load(self):
        try:
            d = json.loads(STATE.read_text())
            self.capital = float(d.get("capital", self.capital))
            self.positions = d.get("positions", {})
            self.trades = d.get("trades", [])[-3000:]
            self.last_entry_day = d.get("last_entry_day", {})
        except (OSError, ValueError, TypeError):
            pass

    def _save(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"capital":self.capital,"positions":self.positions,
            "trades":self.trades[-3000:],"last_entry_day":self.last_entry_day,
            "updated_at":self.last_update}, default=str))
        tmp.replace(STATE)

    @staticmethod
    def _num(x, default=0.0):
        try:
            v=float(x)
            return v if pd.notna(v) else default
        except (TypeError,ValueError):
            return default

    def on_bar(self, symbol: str, bar: dict, market_data=None, index_symbol=None):
        if symbol.startswith("NIFTY") or symbol.startswith("BANKNIFTY"):
            return
        with self.lock:
            now = bar.get("timestamp", datetime.now())
            if isinstance(now, str):
                now = pd.Timestamp(now).to_pydatetime()
            day = now.date().isoformat()
            frame = market_data.get_frame(symbol) if market_data else None
            if frame is None or len(frame) < 55:
                return
            close = frame["close"].astype(float)
            high, low, vol = frame["high"].astype(float), frame["low"].astype(float), frame["volume"].astype(float)
            px = self._num(close.iloc[-1])
            if px <= 0: return
            atr = self._num((high-low).rolling(14).mean().iloc[-1])
            if atr <= 0: return
            ema20 = self._num(close.ewm(span=20, adjust=False).mean().iloc[-1])
            ema50 = self._num(close.ewm(span=50, adjust=False).mean().iloc[-1])
            prev_high = self._num(high.shift(1).rolling(20).max().iloc[-1])
            avgvol = self._num(vol.shift(1).rolling(20).mean().iloc[-1])
            relvol = self._num(vol.iloc[-1] / avgvol, 0) if avgvol > 0 else 0
            ret20 = self._num(close.pct_change(20).iloc[-1] * 100)
            # Market regime: require the configured broad index to be above its EMA20 when available.
            regime_ok = True
            if market_data and index_symbol:
                idx = market_data.get_frame(index_symbol)
                if idx is not None and len(idx) >= 25:
                    ic = idx["close"].astype(float)
                    regime_ok = self._num(ic.iloc[-1]) >= self._num(ic.ewm(span=20,adjust=False).mean().iloc[-1])
            pos = self.positions.get(symbol)
            if pos:
                pos["last_price"] = px
                pos["high_water"] = max(self._num(pos.get("high_water"), px), px)
                exit_reason = None
                if px <= self._num(pos["stop"]): exit_reason = "stop"
                elif px >= self._num(pos["target"]): exit_reason = "target"
                elif now.time() >= time(15,10): exit_reason = "intraday_squareoff"
                if exit_reason:
                    self._close(symbol, px, now, exit_reason)
                else:
                    self._save()
                return
            # One fresh entry attempt per symbol/day; long-only cash equity.
            if self.last_entry_day.get(symbol) == day or not regime_ok:
                return
            if len(self.positions) >= MAX_POSITIONS:
                return
            equity = self._equity()
            exposure = sum(self._num(p["qty"])*self._num(p["last_price"]) for p in self.positions.values())
            if exposure >= equity * MAX_EXPOSURE: return
            breakout = px > prev_high and ema20 > ema50 and relvol >= 1.35
            pullback = ema20 > ema50 and px > ema20 and self._num(low.iloc[-1]) <= ema20 + 0.25*atr and relvol >= 1.1
            trend = ema20 > ema50 and ret20 > 1.0 and px > ema20 and relvol >= 1.0
            score = 0
            score += 35 if breakout else 0
            score += 25 if pullback else 0
            score += 20 if trend else 0
            score += min(10, max(0, (relvol-1)*8))
            score += 10 if regime_ok else 0
            if score < 65: 
                return
            entry = px * (1+SLIPPAGE)
            stop = entry - 1.5*atr
            risk_per_share = max(entry-stop, entry*0.005)
            qty = int((equity*RISK_FRACTION)/risk_per_share)
            max_qty = int(max(0, equity*MAX_EXPOSURE-exposure)/entry)
            qty = min(qty, max_qty)
            if qty <= 0: return
            strategy = "momentum_breakout" if breakout else ("trend_pullback" if pullback else "trend_continuation")
            self.positions[symbol] = {"symbol":symbol,"side":"BUY","qty":qty,"entry":round(entry,2),
                "last_price":px,"stop":round(stop,2),"target":round(entry+2.5*risk_per_share,2),
                "opened_at":now.isoformat(),"strategy":strategy,"score":round(score,1),
                "high_water":px,"atr":round(atr,3)}
            self.last_entry_day[symbol] = day
            self.candidates.insert(0,{"symbol":symbol,"price":round(px,2),"score":round(score,1),
                "strategy":strategy,"regime":"bullish","timestamp":now.isoformat()})
            self.candidates = self.candidates[:100]
            self.last_update = datetime.now().isoformat()
            self._save()

    def _close(self, symbol, price, now, reason):
        p=self.positions.pop(symbol)
        exit_px=price*(1-SLIPPAGE)
        gross=(exit_px-p["entry"])*p["qty"]
        costs=(p["entry"]+exit_px)*p["qty"]*ROUND_TRIP_COST/2
        net=gross-costs
        trade={"symbol":symbol,"side":"BUY","qty":p["qty"],"entry":p["entry"],
            "exit":round(exit_px,2),"gross_pnl":round(gross,2),"charges_est":round(costs,2),
            "net_pnl":round(net,2),"strategy":p["strategy"],"score":p["score"],
            "opened_at":p["opened_at"],"closed_at":now.isoformat(),"exit_reason":reason}
        self.trades.append(trade)
        self._save()

    def _equity(self):
        realized=sum(self._num(t.get("net_pnl")) for t in self.trades)
        unreal=sum((self._num(p.get("last_price"))-self._num(p.get("entry")))*self._num(p.get("qty")) for p in self.positions.values())
        return self.capital+realized+unreal

    def status(self):
        with self.lock:
            realized=sum(self._num(t.get("net_pnl")) for t in self.trades)
            unreal=sum((self._num(p.get("last_price"))-self._num(p.get("entry")))*self._num(p.get("qty")) for p in self.positions.values())
            wins=sum(1 for t in self.trades if self._num(t.get("net_pnl"))>0)
            losses=sum(1 for t in self.trades if self._num(t.get("net_pnl"))<0)
            gp=sum(self._num(t.get("net_pnl")) for t in self.trades if self._num(t.get("net_pnl"))>0)
            gl=abs(sum(self._num(t.get("net_pnl")) for t in self.trades if self._num(t.get("net_pnl"))<0))
            return {"engine":"Intelligent Paper","mode":"PAPER_ONLY","feed_attached":self.feed_attached,
                "status":"running" if self.feed_attached else "waiting_for_primary_live_feed",
                "capital":self.capital,"equity":round(self.capital+realized+unreal,2),
                "realized_pnl":round(realized,2),"unrealized_pnl":round(unreal,2),
                "positions":list(self.positions.values()),"trades":self.trades[-100:],
                "candidates":self.candidates[:25],"closed_trades":len(self.trades),
                "win_rate":round(100*wins/max(1,wins+losses),1) if self.trades else None,
                "profit_factor":round(gp/gl,2) if gl else (None if not gp else "∞"),
                "last_update":self.last_update,"risk_per_trade_pct":RISK_FRACTION*100,
                "max_positions":MAX_POSITIONS,"execution_guard":"No broker connection; simulated fills only"}
