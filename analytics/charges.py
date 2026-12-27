"""Upstox brokerage and Indian statutory charges for NSE equity.

Uses the published Upstox intraday schedule: ₹20 per executed order or
0.1% of turnover, whichever is lower; NSE equity transaction charges from
1 March 2026; STT, SEBI, stamp duty and GST. Refresh rates when the official
schedule changes. These are estimates, not a broker contract note.
"""
from __future__ import annotations

from dataclasses import dataclass

from utils.types import ProductType, Side


@dataclass
class ChargeConfig:
    intraday_brokerage_pct: float = 0.1       # Upstox: % of turnover, capped
    brokerage_cap: float = 20.0               # ₹ per executed order
    stt_intraday_sell_pct: float = 0.025      # STT on sell side (intraday)
    stt_delivery_pct: float = 0.1             # STT both sides (delivery)
    exch_txn_pct: float = 0.00307             # NSE equity from 1 Mar 2026
    sebi_pct: float = 0.0001
    stamp_buy_pct: float = 0.003              # intraday stamp (buy side)
    gst_pct: float = 18.0                     # on brokerage + txn charges


class ChargesModel:
    def __init__(self, cfg: ChargeConfig | None = None):
        self.cfg = cfg or ChargeConfig()

    def _brokerage(self, turnover: float, product: ProductType) -> float:
        if product is ProductType.CNC:
            return 0.0
        return min(self.cfg.brokerage_cap, turnover * self.cfg.intraday_brokerage_pct / 100.0)

    def round_trip(self, entry_price: float, exit_price: float, qty: int,
                   product: ProductType = ProductType.MIS) -> float:
        """Total charges for a full buy+sell round trip (both legs)."""
        buy_turnover = entry_price * qty
        sell_turnover = exit_price * qty
        turnover = buy_turnover + sell_turnover

        brokerage = self._brokerage(buy_turnover, product) + self._brokerage(sell_turnover, product)

        if product is ProductType.CNC:
            stt = (buy_turnover + sell_turnover) * self.cfg.stt_delivery_pct / 100.0
        else:
            stt = sell_turnover * self.cfg.stt_intraday_sell_pct / 100.0

        exch = turnover * self.cfg.exch_txn_pct / 100.0
        sebi = turnover * self.cfg.sebi_pct / 100.0
        stamp = buy_turnover * self.cfg.stamp_buy_pct / 100.0
        gst = (brokerage + exch) * self.cfg.gst_pct / 100.0
        return round(brokerage + stt + exch + sebi + stamp + gst, 2)
