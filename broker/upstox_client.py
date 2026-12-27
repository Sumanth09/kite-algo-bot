"""Upstox API adapter. Live order methods are implemented but guarded by app-level ALLOW_LIVE."""
from __future__ import annotations
import time
from collections import deque
from typing import Dict, List, Optional
from urllib.parse import quote
import requests
from broker.base import BrokerBase, BrokerError
from utils.helpers import round_to_tick
from utils.logger import get_logger
from utils.types import Order, OrderStatus, OrderType, ProductType, Side

log = get_logger("upstox")
API = "https://api.upstox.com"
HFT = "https://api-hft.upstox.com"
STATUS = {"complete": OrderStatus.COMPLETE, "rejected": OrderStatus.REJECTED,
          "cancelled": OrderStatus.CANCELLED, "open": OrderStatus.OPEN,
          "trigger pending": OrderStatus.OPEN, "put order req received": OrderStatus.PENDING,
          "validation pending": OrderStatus.PENDING, "pending": OrderStatus.PENDING}

class UpstoxBroker(BrokerBase):
    name = "upstox"
    def __init__(self, access_token: str, instruments=None, per_second: float=3.0,
                 per_day: int=200, retries: int=3):
        if not access_token:
            raise BrokerError("UPSTOX_ACCESS_TOKEN is required.")
        self.token = access_token
        self.instruments = instruments
        self.retries = retries
        self._last_order = 0.0
        self._orders_today = 0
        self._per_second = max(0.2, per_second)
        self._per_day = per_day
        self._ltp_cache: Dict[str,float] = {}
        self._health_checked_at = 0.0
        self._health_cached = False
        self.last_health_error = None
        self._health_cache_seconds = 20.0
        self.session = requests.Session()
        self.session.headers.update({"Accept":"application/json","Authorization":f"Bearer {access_token}"})

    def _request(self, method, url, **kwargs):
        last = None
        for attempt in range(self.retries + 1):
            try:
                r = self.session.request(method, url, timeout=15, **kwargs)
                if r.status_code == 401:
                    raise BrokerError(
                        "Upstox access token is invalid or expired (HTTP 401). "
                        "Reconnect Upstox from Setup → Connect Upstox before starting live-data paper trading."
                    )
                if r.status_code >= 400:
                    raise BrokerError(f"Upstox API {r.status_code}: {r.text[:500]}")
                data = r.json()
                if data.get("status") == "error":
                    raise BrokerError(str(data))
                return data.get("data", data)
            except (requests.RequestException, ValueError) as exc:
                last = exc
                if attempt >= self.retries: break
                time.sleep(min(2 ** attempt, 5))
        raise BrokerError(str(last or "Upstox request failed"))

    def instrument_key(self, symbol: str) -> str:
        inst = self.instruments.get(symbol) if self.instruments else None
        if not inst or not isinstance(inst.token, str) or "|" not in inst.token:
            raise BrokerError(f"No Upstox instrument key resolved for {symbol}. Refresh instrument master.")
        return inst.token

    def _throttle(self):
        if self._orders_today >= self._per_day:
            raise BrokerError(f"Daily order cap ({self._per_day}) reached.")
        wait = 1.0/self._per_second - (time.monotonic()-self._last_order)
        if wait > 0: time.sleep(wait)
        self._last_order = time.monotonic()
        self._orders_today += 1

    @staticmethod
    def _product(p):
        return "I" if p is ProductType.MIS else "D" if p is ProductType.CNC else "I"
    @staticmethod
    def _order_type(t):
        return {OrderType.MARKET:"MARKET", OrderType.LIMIT:"LIMIT",
                OrderType.SL:"SL", OrderType.SLM:"SL-M"}[t]

    def place_order(self, order: Order) -> Order:
        if order.quantity <= 0: raise BrokerError("Order quantity must be positive.")
        if order.order_type is OrderType.LIMIT and not order.price: raise BrokerError("LIMIT order missing price.")
        if order.order_type in (OrderType.SL, OrderType.SLM) and not order.trigger_price:
            raise BrokerError("Stop order missing trigger_price.")
        self._throttle()
        key = self.instrument_key(order.symbol)
        payload = {"quantity":int(order.quantity), "product":self._product(order.product),
          "validity":"DAY", "price":round_to_tick(order.price or 0, self.instruments.tick_size(order.symbol)),
          "tag":(order.tag or "algo")[:20], "instrument_token":key,
          "order_type":self._order_type(order.order_type),
          "transaction_type":order.side.value, "disclosed_quantity":0,
          "trigger_price":round_to_tick(order.trigger_price or 0, self.instruments.tick_size(order.symbol)),
          "is_amo":False, "slice":False, "market_protection":-1}
        try:
            data=self._request("POST", f"{HFT}/v3/order/place", json=payload)
            order.order_id=str(data.get("order_id") or data.get("orderId") or "")
            order.status=OrderStatus.PENDING
            if not order.order_id: raise BrokerError(f"Upstox place order returned no order_id: {data}")
        except Exception as exc:
            order.status=OrderStatus.REJECTED; order.status_message=str(exc)
            log.error("Upstox order rejected: %s", exc)
        return order

    def modify_order(self, order_id: str, **changes) -> Order:
        self._throttle()
        payload={"order_id":order_id,"validity":"DAY","order_type":"SL-M","price":0,
                 "trigger_price":float(changes.get("trigger_price") or 0)}
        if "price" in changes and changes["price"] is not None:
            payload["price"]=float(changes["price"])
            payload["order_type"]="SL" if payload["price"] else "SL-M"
        if "quantity" in changes: payload["quantity"]=int(changes["quantity"])
        self._request("PUT", f"{HFT}/v3/order/modify", json=payload)
        return self.order_status(order_id)

    def cancel_order(self, order_id: str) -> None:
        self._throttle()
        self._request("DELETE", f"{HFT}/v3/order/cancel", params={"order_id":order_id})

    def order_status(self, order_id: str) -> Order:
        rows=self._request("GET", f"{API}/v2/order/details", params={"order_id":order_id})
        if isinstance(rows,list): row=rows[-1] if rows else {}
        else: row=rows or {}
        sym=row.get("trading_symbol","")
        try: side=Side(row.get("transaction_type","BUY"))
        except Exception: side=Side.BUY
        try: typ=OrderType(row.get("order_type","MARKET"))
        except Exception: typ=OrderType.MARKET
        try: prod=ProductType.MIS if row.get("product")=="I" else ProductType.CNC
        except Exception: prod=ProductType.MIS
        o=Order(symbol=sym,side=side,quantity=int(row.get("quantity",0) or 0),order_type=typ,
          product=prod,order_id=order_id)
        o.status=STATUS.get(str(row.get("status","pending")).lower(),OrderStatus.PENDING)
        o.filled_qty=int(row.get("filled_quantity",0) or 0)
        o.average_price=float(row.get("average_price",0) or 0)
        o.status_message=str(row.get("status_message") or "")
        return o

    def get_positions(self) -> List[Dict]:
        return self._request("GET", f"{API}/v2/portfolio/short-term-positions") or []

    def available_margin(self) -> float:
        data=self._request("GET", f"{API}/v2/user/get-funds-and-margin", params={"segment":"SEC"})
        return float((data.get("equity") or {}).get("available_margin",0) or 0)

    def ltp(self, symbol: str) -> Optional[float]:
        try:
            key=self.instrument_key(symbol)
            data=self._request("GET", f"{API}/v3/market-quote/ltp", params={"instrument_key":key})
            row=data.get(key) or next(iter(data.values()),{})
            px=float(row.get("last_price",0) or 0)
            if px: self._ltp_cache[symbol]=px
            return px or self._ltp_cache.get(symbol)
        except Exception as exc:
            log.warning("LTP fetch failed for %s: %s",symbol,exc)
            return self._ltp_cache.get(symbol)

    def healthy(self) -> bool:
        """Rate-limited broker health probe with cached result and diagnostics."""
        now = time.monotonic()
        if now - self._health_checked_at < self._health_cache_seconds:
            return self._health_cached
        self._health_checked_at = now
        try:
            self._request("GET", f"{API}/v2/user/profile")
            self._health_cached = True
            self.last_health_error = None
            return True
        except Exception as exc:
            self._health_cached = False
            self.last_health_error = str(exc)[:240]
            log.warning("Upstox broker health probe failed: %s", self.last_health_error)
            return False

    def profile(self):
        return self._request("GET", f"{API}/v2/user/profile")
