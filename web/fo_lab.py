"""Isolated F&O paper lab. Never imports or calls broker order-placement APIs."""
from __future__ import annotations
import json, os, threading
from datetime import datetime, date, time as clock_time
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any
import requests

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / "fo_lab_state.json"
LOCK = threading.RLock()
CAPITAL = 200000.0
MAX_PREMIUM_RISK = 5000.0
MAX_DAILY_LOSS = 4000.0
TZ = ZoneInfo("Asia/Kolkata")
ENTRY_START = clock_time(9, 20)
ENTRY_CUTOFF = clock_time(14, 30)
SQUARE_OFF = clock_time(15, 10)


def _now():
    return datetime.now(TZ)


def _option_charges(buy_value: float, sell_value: float = 0.0):
    """Indicative NSE index-option charges using published Upstox rates (Dec 2026).
    GST is applied to brokerage + exchange + SEBI + IPFT, not STT/stamp duty.
    """
    buy_value = max(0.0, float(buy_value))
    sell_value = max(0.0, float(sell_value))
    brokerage_buy = 20.0 if buy_value else 0.0
    brokerage_sell = 20.0 if sell_value else 0.0
    exchange = (buy_value + sell_value) * 0.0003553
    sebi = (buy_value + sell_value) * 0.0000001
    # Upstox states IPFT is combined with exchange transaction charges.
    stt = sell_value * 0.0015
    stamp = buy_value * 0.00003
    gst = (brokerage_buy + brokerage_sell + exchange + sebi) * 0.18
    buy_gst = (brokerage_buy + buy_value * (0.0003553 + 0.0000001)) * 0.18
    sell_gst = (brokerage_sell + sell_value * (0.0003553 + 0.0000001)) * 0.18
    buy_charges = brokerage_buy + buy_value * (0.0003553 + 0.0000001) + stamp + buy_gst
    sell_charges = brokerage_sell + sell_value * (0.0003553 + 0.0000001) + stt + sell_gst
    return {"buy": round(buy_charges, 2), "sell": round(sell_charges, 2),
            "total": round(round(buy_charges, 2) + round(sell_charges, 2), 2), "gst": round(gst, 2),
            "brokerage": round(brokerage_buy + brokerage_sell, 2),
            "stt": round(stt, 2), "stamp_duty": round(stamp, 2)}

UNDERLYINGS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
}

def _token():
    return os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()


def quote_is_fresh(row, max_age_seconds=90):
    """Require a recent exchange snapshot timestamp for every entry/exit quote."""
    raw = row.get("quote_time")
    if not raw:
        return False
    try:
        if isinstance(raw, (int, float)) or str(raw).strip().isdigit():
            value=float(raw)
            stamp = datetime.fromtimestamp(value/1000 if value > 10_000_000_000 else value, TZ)
        else:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=TZ)
            stamp = stamp.astimezone(TZ)
        age = (_now()-stamp).total_seconds()
        return -5 <= age <= max_age_seconds
    except (TypeError, ValueError, OverflowError):
        return False

def full_quote(instrument_key):
    """Fetch an exchange-time-stamped full quote and best bid/ask depth."""
    data=_api("/v2/market-quote/quotes", {"instrument_key":str(instrument_key)})
    if not isinstance(data, dict) or not data:
        raise RuntimeError("Upstox did not return a full quote for this option.")
    quote=next((v for v in data.values() if isinstance(v,dict) and
                v.get("instrument_token")==instrument_key), None)
    if quote is None and len(data)==1:
        quote=next(iter(data.values()))
    if not isinstance(quote,dict):
        raise RuntimeError("Could not match Upstox full quote to the selected option.")
    depth=quote.get("depth") or {}
    bids=depth.get("buy") or []
    asks=depth.get("sell") or []
    bid=(bids[0] if bids else {})
    ask=(asks[0] if asks else {})
    return {"instrument_key":instrument_key,"bid":float(bid.get("price") or 0),
            "ask":float(ask.get("price") or 0),"bid_qty":float(bid.get("quantity") or 0),
            "ask_qty":float(ask.get("quantity") or 0),"volume":float(quote.get("volume") or 0),
            "oi":float(quote.get("oi") or 0),"quote_time":quote.get("timestamp"),
            "last_trade_time":quote.get("last_trade_time"),"last_price":float(quote.get("last_price") or 0)}


def _load():
    if not STATE.exists():
        return {"starting_capital": CAPITAL, "cash": CAPITAL, "positions": [], "trades": [], "created_at": datetime.now().isoformat()}
    try:
        d=json.loads(STATE.read_text())
        d.setdefault("starting_capital", CAPITAL); d.setdefault("cash", CAPITAL)
        d.setdefault("positions", []); d.setdefault("trades", [])
        return d
    except Exception:
        return {"starting_capital": CAPITAL, "cash": CAPITAL, "positions": [], "trades": []}

def _save(d):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp=STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2))
    tmp.replace(STATE)

def _api(path, params):
    token=_token()
    if not token: raise RuntimeError("Upstox is disconnected. Connect Upstox in the main dashboard to load real F&O quotes.")
    r=requests.get("https://api.upstox.com"+path, params=params,
        headers={"Accept":"application/json","Authorization":"Bearer "+token}, timeout=15)
    if r.status_code == 401: raise RuntimeError("Upstox authorization expired. Reconnect Upstox in the main dashboard.")
    r.raise_for_status()
    body=r.json()
    if body.get("status") not in (None, "success"): raise RuntimeError(str(body)[:250])
    return body.get("data") or []

def connection():
    if not _token(): return {"connected":False,"message":"Upstox token not found. Connect Upstox from the main dashboard."}
    try:
        r=requests.get("https://api.upstox.com/v2/user/profile",headers={"Authorization":"Bearer "+_token(),"Accept":"application/json"},timeout=10)
        if r.status_code==401: return {"connected":False,"message":"Upstox token expired. Reconnect from the main dashboard."}
        r.raise_for_status()
        return {"connected":True,"message":"Live Upstox market data connected."}
    except Exception as e: return {"connected":False,"message":"Upstox connection check failed: "+str(e)[:160]}

def chain(symbol="NIFTY", expiry="current_week"):
    symbol=symbol.upper()
    if symbol not in UNDERLYINGS: raise ValueError("Choose NIFTY or BANKNIFTY.")
    contracts=_api("/v2/option/contract", {"instrument_key":UNDERLYINGS[symbol]})
    local_today=_now().date()
    expiries=sorted({str(c.get("expiry"))[:10] for c in contracts if c.get("expiry") and str(c.get("expiry"))[:10] >= local_today.isoformat()})
    if expiry in ("current_week","next_week","current_month","next_month"):
        if not expiries: raise RuntimeError("Upstox returned no upcoming option expiries.")
        if expiry == "current_week": expiry=expiries[0]
        elif expiry == "next_week": expiry=expiries[min(1,len(expiries)-1)]
        elif expiry == "current_month": expiry=next((e for e in expiries if e[:7] == local_today.isoformat()[:7]),expiries[0])
        else: expiry=next((e for e in expiries if e[:7] > local_today.isoformat()[:7]),expiries[min(1,len(expiries)-1)])
    rows=_api("/v2/option/chain", {"instrument_key":UNDERLYINGS[symbol],"expiry_date":expiry})
    contracts=[c for c in contracts if str(c.get("expiry"))[:10] == expiry]
    lot_sizes={c.get("instrument_key"):int(c.get("lot_size") or 0) for c in contracts if c.get("instrument_key")}
    clean=[]
    for r in rows:
        for side,key in (("CE","call_options"),("PE","put_options")):
            opt=r.get(key) or {}; md=opt.get("market_data") or {}; gr=opt.get("option_greeks") or {}
            if not opt.get("instrument_key"): continue
            clean.append({"underlying":symbol,"expiry":r.get("expiry"),"strike":r.get("strike_price"),"side":side,
                "instrument_key":opt.get("instrument_key"),"ltp":md.get("ltp"),"bid":md.get("bid_price"),
                "ask":md.get("ask_price"),"bid_qty":md.get("bid_qty"),"ask_qty":md.get("ask_qty"),
                "quote_time":md.get("last_trade_time") or md.get("timestamp"),
                "volume":md.get("volume"),"oi":md.get("oi"),"pcr":r.get("pcr"),
                "delta":gr.get("delta"),"theta":gr.get("theta"),"iv":gr.get("iv"),"lot_size":lot_sizes.get(opt.get("instrument_key"))})
    return {"underlying":symbol,"expiry":expiry,"rows":clean,"spot":(rows[0].get("underlying_spot_price") if rows else None),
            "updated_at":datetime.now().isoformat(timespec="seconds")}

def status():
    with LOCK:
        d=_load()
        positions=d["positions"]
        position_views=[]
        unrealized_gross=0.0
        unrealized_net=0.0
        for p in positions:
            mark=float(p.get("mark") or p["entry_price"]); qty=int(p["qty"])
            gross=(mark-float(p["entry_price"]))*qty
            est=_option_charges(float(p.get("entry_value") or p["entry_price"]*qty), mark*qty)
            entry_fee=float(p.get("entry_charges") or est["buy"])
            net=gross-entry_fee-est["sell"]
            unrealized_gross += gross
            unrealized_net += net
            position_views.append({**p,"unrealized_gross_pnl":round(gross,2),
                                   "estimated_exit_charges":est["sell"],"unrealized_net_pnl":round(net,2)})
        realized=sum(float(t.get("net_pnl") or 0) for t in d["trades"])
        estimated_exit_fees=sum(_option_charges(float(p.get("entry_value") or p["entry_price"]*int(p["qty"])), float(p.get("mark") or p["entry_price"])*int(p["qty"]))["sell"] for p in positions)
        equity=float(d["cash"])+sum(float(p["qty"])*(float(p.get("mark") or p["entry_price"])) for p in positions)-estimated_exit_fees
        today=_now().date().isoformat()
        today_pnl=sum(float(t.get("net_pnl") or 0) for t in d["trades"] if str(t.get("closed_at","")).startswith(today))
        return {"paper_only":True,"starting_capital":d["starting_capital"],"cash":round(d["cash"],2),
            "equity":round(equity,2),"realized_net_pnl":round(realized,2),"unrealized_pnl":round(unrealized_net,2),
            "unrealized_gross_pnl":round(unrealized_gross,2),"today_net_pnl":round(today_pnl,2),
            "positions":position_views,"trades":list(reversed(d["trades"][-100:])),
            "limits":{"max_premium_risk_per_trade":MAX_PREMIUM_RISK,"max_daily_loss":MAX_DAILY_LOSS,"max_open_positions":2,
                      "entry_start":"09:20","entry_cutoff":"14:30","square_off":"15:10"},
            "charge_model":"Indicative Upstox NSE index-options charges; actual contract note may differ."}

def open_paper(body:dict):
    key=str(body.get("instrument_key") or "")
    side=str(body.get("side") or "").upper()
    underlying=str(body.get("underlying") or "").upper()
    expiry=str(body.get("expiry") or "")
    if not key.startswith("NSE_FO|") or side not in ("CE","PE") or underlying not in UNDERLYINGS:
        raise ValueError("Only NSE NIFTY/BANKNIFTY index option contracts are enabled in this paper-only first release.")
    now=_now()
    if now.weekday() >= 5 or not (ENTRY_START <= now.time() < ENTRY_CUTOFF):
        raise ValueError("F&O paper entries are allowed only on NSE trading days from 09:20 to 14:30 IST. Open positions can still be closed later.")
    # Never trust a browser-supplied premium or lot size. Re-read the live chain
    # and contract master on the server immediately before recording the paper fill.
    live=next((r for r in chain(underlying,expiry)["rows"] if r["instrument_key"]==key),None)
    if not live: raise ValueError("Contract is no longer present in the current Upstox option chain.")
    fresh=full_quote(key)
    if not quote_is_fresh(fresh): raise ValueError("Upstox full quote is stale; refusing a paper entry.")
    try: qty=int(body.get("qty") or 0); ask=float(fresh.get("ask") or 0); lot=int(live.get("lot_size") or 0)
    except Exception: raise ValueError("Invalid quantity or live contract metadata.")
    if qty<=0 or lot<=0 or qty%lot: raise ValueError("Quantity must be a whole number of live contract lots.")
    if ask<=0 or float(fresh.get("bid") or 0)<=0: raise ValueError("No valid live bid/ask depth; refusing a paper fill without a real quote.")
    if (ask-float(fresh["bid"]))/ask > 0.06: raise ValueError("Live option spread exceeds 6%; refusing a poor paper entry.")
    if float(fresh.get("ask_qty") or 0)<qty or float(fresh.get("bid_qty") or 0)<qty: raise ValueError("Live bid/ask depth is smaller than the requested paper quantity.")
    if ask*qty>MAX_PREMIUM_RISK: raise ValueError("Premium risk exceeds ₹5,000 per trade. Reduce quantity or choose a lower-premium contract.")
    with LOCK:
        d=_load()
        if len(d["positions"])>=2: raise ValueError("Maximum 2 open F&O paper positions.")
        today=_now().date().isoformat()
        pnl=sum(float(t.get("net_pnl") or 0) for t in d["trades"] if str(t.get("closed_at","")).startswith(today))
        if pnl+float(status().get("unrealized_pnl") or 0)<=-MAX_DAILY_LOSS: raise ValueError("Daily net loss limit reached, including open-position mark-to-market; new F&O entries are disabled.")
        if any(p["instrument_key"]==key for p in d["positions"]): raise ValueError("This contract is already open.")
        cost=ask*qty
        entry_charges=_option_charges(cost, 0.0)["buy"]
        if cost+entry_charges>MAX_PREMIUM_RISK: raise ValueError("Premium plus estimated entry charges exceeds the ₹5,000 per-trade risk budget.")
        if cost+entry_charges>d["cash"]: raise ValueError("Insufficient F&O paper cash including estimated entry charges.")
        pos={"id":str(int(_now().timestamp()*1000)),"instrument_key":key,"underlying":underlying,
            "expiry":live.get("expiry"),"strike":float(live.get("strike")),"side":side,"qty":qty,"lot_size":lot,
            "entry_price":ask,"mark":ask,"peak_mark":ask,"entry_value":round(cost,2),"entry_charges":entry_charges,
            "opened_at":_now().isoformat(timespec="seconds")}
        d["cash"]=round(d["cash"]-cost-entry_charges,2); d["positions"].append(pos); _save(d)
        return {"ok":True,"position":pos,"status":status()}

def refresh_marks():
    with LOCK:
        d=_load()
        groups={(p["underlying"],p["expiry"]) for p in d["positions"]}
        for sym, exp in groups:
            try:
                for p in d["positions"]:
                    if p["underlying"] != sym or p["expiry"] != exp:
                        continue
                    q=full_quote(p["instrument_key"])
                    if quote_is_fresh(q) and float(q.get("bid") or 0)>0:
                        p["mark"]=float(q["bid"])
                        p["peak_mark"]=max(float(p.get("peak_mark") or p["entry_price"]), float(q["bid"]))
            except Exception:
                continue
        _save(d)
        return status()

def mark_positions(quotes):
    with LOCK:
        d=_load(); changed=False
        for p in d["positions"]:
            q=quotes.get(p["instrument_key"])
            if q and float(q.get("bid") or 0)>0:
                p["mark"]=float(q["bid"]); changed=True
        if changed: _save(d)
        return status()

def close_paper(position_id):
    with LOCK:
        d=_load()
        pos=next((p for p in d["positions"] if p["id"]==str(position_id)),None)
        if not pos: raise ValueError("Open paper position not found.")
        # Refresh from the official option chain; use bid-side exit to avoid optimistic LTP fills.
        q=full_quote(pos["instrument_key"])
        bid=float(q.get("bid") or 0)
        if bid<=0 or not quote_is_fresh(q): raise ValueError("No fresh live bid quote available. Position remains open; no assumed fill was recorded.")
        gross=round((bid-float(pos["entry_price"]))*int(pos["qty"]),2)
        sell_value=bid*int(pos["qty"])
        charges=_option_charges(float(pos.get("entry_value") or pos["entry_price"]*int(pos["qty"])), sell_value)
        buy_charges=float(pos.get("entry_charges") or charges["buy"])
        sell_charges=charges["sell"]
        net=round(gross-buy_charges-sell_charges,2)
        d["cash"]=round(d["cash"]+sell_value-sell_charges,2)
        trade={**pos,"exit_price":bid,"gross_pnl":gross,"charges_est":round(buy_charges+sell_charges,2),
            "buy_charges":buy_charges,"sell_charges":sell_charges,"net_pnl":net,
            "closed_at":_now().isoformat(timespec="seconds"),"exit_reason":"manual_paper_exit"}
        d["trades"].append(trade); d["positions"].remove(pos); _save(d)
        return {"ok":True,"trade":trade,"status":status()}
