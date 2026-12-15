"""Upstox instrument metadata and canonical-symbol lookup."""
from __future__ import annotations
import gzip, json
from dataclasses import dataclass
from typing import Dict, List, Optional, Union
import requests
from utils.logger import get_logger
logger=get_logger("instruments")
_DEFAULT_TICK=0.05
_INDEX_LOTS={"NIFTY 50":1,"NIFTY BANK":1}

@dataclass
class Instrument:
    symbol:str
    token:Union[int,str]
    tick_size:float=_DEFAULT_TICK
    lot_size:int=1
    exchange:str="NSE"
    segment:str="EQ"

class InstrumentMaster:
    def __init__(self): self._by_symbol:Dict[str,Instrument]={}
    def register(self,inst:Instrument): self._by_symbol[inst.symbol]=inst
    def get(self,symbol:str)->Optional[Instrument]: return self._by_symbol.get(symbol)
    def tick_size(self,symbol:str)->float:
        inst=self.get(symbol); return inst.tick_size if inst else _DEFAULT_TICK
    def lot_size(self,symbol:str)->int:
        inst=self.get(symbol); return inst.lot_size if inst else _INDEX_LOTS.get(symbol,1)
    def token(self,symbol:str)->Optional[Union[int,str]]:
        inst=self.get(symbol); return inst.token if inst else None
    def symbols(self)->List[str]: return list(self._by_symbol)
    def load_defaults(self,symbols:List[str],start_token:int=100000):
        for i,sym in enumerate(symbols):
            self.register(Instrument(sym,start_token+i,lot_size=_INDEX_LOTS.get(sym,1),
                segment="INDEX" if sym in _INDEX_LOTS else "EQ"))
    def load_from_upstox(self,symbols:Optional[List[str]]=None):
        """Load official BOD JSON; use unique instrument_key values, never exchange_token."""
        url="https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
        response=requests.get(url,timeout=45); response.raise_for_status()
        raw=response.content
        if raw[:2]==b"\x1f\x8b": raw=gzip.decompress(raw)
        rows=json.loads(raw.decode("utf-8"))
        wanted={s.upper() for s in symbols or []}
        loaded=0
        for row in rows:
            segment=row.get("segment","")
            # NIFTY 500 includes NSE-listed REIT/InvIT (RR) and trade-to-trade (BE) constituents too.
            if segment not in ("NSE_EQ","NSE_INDEX") or row.get("instrument_type") not in ("EQ","INDEX","BE","RR"): continue
            if segment == "NSE_INDEX":
                sym=(row.get("name") or row.get("trading_symbol") or "").strip()
                upper=sym.upper()
                if upper == "NIFTY 50": sym="NIFTY 50"
                elif upper == "NIFTY BANK": sym="NIFTY BANK"
            else:
                sym=(row.get("trading_symbol") or row.get("short_name") or "").strip()
            norm=sym.upper()
            if wanted and norm not in wanted: continue
            key=row.get("instrument_key")
            if not key: continue
            tick=float(row.get("tick_size") or 5.0)
            if tick>=1: tick/=100.0
            self.register(Instrument(norm,key,tick_size=tick,lot_size=int(row.get("lot_size") or 1),
                exchange="NSE",segment=segment))
            loaded+=1
        missing=wanted-set(self._by_symbol)
        if missing: logger.warning("Upstox instrument master missing symbols: %s",", ".join(sorted(missing)))
        logger.info("Loaded %d Upstox instruments from BOD master.",loaded)
        return loaded
    def load_drivers_from_upstox(self,driver_map:Dict[str,str])->List[str]:
        resolved=[]
        for canonical,key in (driver_map or {}).items():
            if "|" not in key: continue
            self.register(Instrument(canonical,key,segment=key.split("|",1)[0]))
            resolved.append(canonical)
        return resolved
