"""Broker abstraction with a live Zerodha Kite implementation and a SQLite paper broker.

Order and GTT *placement* is never retried automatically, because a retry could duplicate an
order. Only read calls are retried.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Mapping

import requests

from .constants import EXCHANGE
from .utils import retry, today_ist

try:  # kiteconnect is a hard dependency for live mode; keep import soft for type checks
    from kiteconnect import exceptions as kex

    _NETWORK_ERRORS: tuple[type[BaseException], ...] = (
        requests.RequestException, ConnectionError, TimeoutError, kex.NetworkException,
    )
    _NOT_FOUND_ERRORS: tuple[type[BaseException], ...] = (
        kex.InputException, kex.GeneralException, kex.DataException,
    )
except ImportError:  # pragma: no cover
    kex = None  # type: ignore[assignment]
    _NETWORK_ERRORS = (requests.RequestException, ConnectionError, TimeoutError)
    _NOT_FOUND_ERRORS = (ValueError,)

log = logging.getLogger(__name__)

# Normalised order statuses
COMPLETE = "COMPLETE"
OPEN = "OPEN"
CANCELLED = "CANCELLED"
REJECTED = "REJECTED"
UNKNOWN = "UNKNOWN"
TERMINAL = frozenset({COMPLETE, CANCELLED, REJECTED})

# Normalised GTT states
GTT_ACTIVE = "ACTIVE"
GTT_SELL_PENDING = "SELL_PENDING"
GTT_FILLED = "FILLED"
GTT_FAILED = "FAILED"
GTT_GONE = "GONE"


@dataclass(frozen=True)
class OrderResult:
    status: str
    filled_qty: int = 0
    avg_price: float | None = None
    message: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL


@dataclass(frozen=True)
class GTTResult:
    state: str
    sell_order_id: str | None = None
    fill_price: float | None = None
    detail: str = ""


@dataclass(frozen=True)
class PlacedOrder:
    order_id: str
    symbol: str
    quantity: int
    price: float


def normalise_status(raw: str | None) -> str:
    s = (raw or "").strip().upper()
    if not s:
        return UNKNOWN
    if s == COMPLETE:
        return COMPLETE
    if s.startswith("CANCELLED"):
        return CANCELLED
    if s.startswith("REJECTED"):
        return REJECTED
    return OPEN  # OPEN, TRIGGER PENDING, VALIDATION PENDING, MODIFY/PUT ORDER REQ RECEIVED, ...


class Broker(ABC):
    is_paper = False

    def update_prices(self, ltps: Mapping[str, float]) -> None:  # noqa: B027
        """Give the broker the latest LTPs (used by the paper broker)."""

    @abstractmethod
    def place_buy_limit(self, symbol: str, quantity: int, price: float, tag: str) -> str: ...

    @abstractmethod
    def place_sell_limit(self, symbol: str, quantity: int, price: float, tag: str) -> str: ...

    @abstractmethod
    def order_status(self, order_id: str) -> OrderResult: ...

    @abstractmethod
    def find_orders_by_tag(self, tag: str) -> list[PlacedOrder]: ...

    @abstractmethod
    def place_gtt_sell(self, symbol: str, quantity: int, trigger_price: float,
                       limit_price: float, last_price: float) -> str: ...

    @abstractmethod
    def gtt_result(self, gtt_id: str) -> GTTResult: ...

    @abstractmethod
    def holdings_qty(self) -> dict[str, int] | None: ...

    @abstractmethod
    def available_cash(self) -> float | None: ...


# ======================================================================================
class KiteBroker(Broker):
    """Live broker backed by ``kiteconnect.KiteConnect``."""

    def __init__(self, kite: Any, exchange: str = EXCHANGE):
        self.kite = kite
        self.exchange = exchange

    # ---- orders --------------------------------------------------------------------------
    def _place(self, side: str, symbol: str, quantity: int, price: float, tag: str) -> str:
        k = self.kite
        log.info("Placing %s %s x%d LIMIT %.2f CNC tag=%s", side, symbol, quantity, price, tag)
        order_id = k.place_order(
            variety=k.VARIETY_REGULAR,
            exchange=self.exchange,
            tradingsymbol=symbol,
            transaction_type=side,
            quantity=int(quantity),
            product=k.PRODUCT_CNC,
            order_type=k.ORDER_TYPE_LIMIT,
            price=float(price),
            validity=k.VALIDITY_DAY,
            tag=tag,
        )
        return str(order_id)

    def place_buy_limit(self, symbol, quantity, price, tag):
        return self._place(self.kite.TRANSACTION_TYPE_BUY, symbol, quantity, price, tag)

    def place_sell_limit(self, symbol, quantity, price, tag):
        return self._place(self.kite.TRANSACTION_TYPE_SELL, symbol, quantity, price, tag)

    @retry(times=3, delay=2, exceptions=_NETWORK_ERRORS)
    def order_status(self, order_id: str) -> OrderResult:
        history = self.kite.order_history(order_id)
        if not history:
            return OrderResult(UNKNOWN)
        last = history[-1]
        avg = last.get("average_price")
        return OrderResult(
            status=normalise_status(last.get("status")),
            filled_qty=int(last.get("filled_quantity") or 0),
            avg_price=float(avg) if avg else None,
            message=str(last.get("status_message") or ""),
        )

    @retry(times=3, delay=2, exceptions=_NETWORK_ERRORS)
    def find_orders_by_tag(self, tag: str) -> list[PlacedOrder]:
        out = []
        for o in self.kite.orders() or []:
            tags = o.get("tags") or []
            if (o.get("tag") == tag or tag in tags) and o.get("transaction_type") == "BUY":
                out.append(PlacedOrder(str(o["order_id"]), o["tradingsymbol"],
                                       int(o.get("quantity") or 0), float(o.get("price") or 0)))
        return out

    # ---- GTT -----------------------------------------------------------------------------
    def place_gtt_sell(self, symbol, quantity, trigger_price, limit_price, last_price):
        k = self.kite
        log.info("Placing GTT SELL %s x%d trigger %.2f limit %.2f (ltp %.2f)",
                 symbol, quantity, trigger_price, limit_price, last_price)
        resp = k.place_gtt(
            trigger_type=k.GTT_TYPE_SINGLE,
            tradingsymbol=symbol,
            exchange=self.exchange,
            trigger_values=[float(trigger_price)],
            last_price=float(last_price),
            orders=[{
                "exchange": self.exchange,
                "tradingsymbol": symbol,
                "transaction_type": k.TRANSACTION_TYPE_SELL,
                "quantity": int(quantity),
                "order_type": k.ORDER_TYPE_LIMIT,
                "product": k.PRODUCT_CNC,
                "price": float(limit_price),
            }],
        )
        return str(resp["trigger_id"])

    def gtt_result(self, gtt_id: str) -> GTTResult:
        try:
            gtt = self._get_gtt(gtt_id)
        except _NOT_FOUND_ERRORS as exc:
            return GTTResult(GTT_GONE, detail=f"GTT not found: {exc}")
        status = str(gtt.get("status") or "").lower()
        if status == "active":
            return GTTResult(GTT_ACTIVE)
        if status != "triggered":
            return GTTResult(GTT_GONE, detail=f"GTT status '{status}'")

        orders = gtt.get("orders") or []
        result = (orders[0].get("result") or {}) if orders else {}
        order_result = result.get("order_result") or {}
        sell_oid = order_result.get("order_id")
        if not sell_oid:
            reason = order_result.get("rejection_reason") or order_result.get("status") or "no order"
            return GTTResult(GTT_FAILED, detail=f"GTT triggered but order failed: {reason}")
        sell_oid = str(sell_oid)
        try:
            st = self.order_status(sell_oid)
        except Exception as exc:  # past-day orders are not queryable on Kite
            log.info("order_history(%s) unavailable: %s", sell_oid, exc)
            st = OrderResult(UNKNOWN)
        if st.status == COMPLETE:
            return GTTResult(GTT_FILLED, sell_oid, st.avg_price or result.get("price"))
        if st.status == OPEN:
            return GTTResult(GTT_SELL_PENDING, sell_oid)
        if st.status in (CANCELLED, REJECTED):
            extra = f" (partially filled {st.filled_qty})" if st.filled_qty else ""
            return GTTResult(GTT_FAILED, sell_oid,
                             detail=f"sell order {st.status}{extra}: {st.message}")
        if str(order_result.get("status", "")).lower() == "success":
            return GTTResult(GTT_FILLED, sell_oid, result.get("price"),
                             detail="order history unavailable; assumed fill at GTT limit price")
        return GTTResult(GTT_FAILED, sell_oid, detail="triggered order state unknown")

    @retry(times=3, delay=2, exceptions=_NETWORK_ERRORS)
    def _get_gtt(self, gtt_id: str) -> dict:
        return self.kite.get_gtt(int(gtt_id))

    # ---- portfolio -----------------------------------------------------------------------
    @retry(times=3, delay=2, exceptions=_NETWORK_ERRORS)
    def holdings_qty(self) -> dict[str, int]:
        qty: dict[str, int] = defaultdict(int)
        for h in self.kite.holdings() or []:
            qty[h["tradingsymbol"]] += int(h.get("quantity") or 0) + int(h.get("t1_quantity") or 0)
        for p in (self.kite.positions() or {}).get("net", []):
            if p.get("product") == "CNC" and p.get("exchange") == self.exchange:
                qty[p["tradingsymbol"]] += int(p.get("quantity") or 0)
        return dict(qty)

    @retry(times=3, delay=2, exceptions=_NETWORK_ERRORS)
    def available_cash(self) -> float:
        m = self.kite.margins("equity")
        net = m.get("net")
        if net is None:
            net = m["available"]["live_balance"]
        return float(net)


# ======================================================================================
class PaperBroker(Broker):
    """Simulated broker for DRY_RUN. Fills at limit price; GTTs trigger when LTP ≥ trigger."""

    is_paper = True

    def __init__(self, db):
        self.db = db
        self._ltps: dict[str, float] = {}

    def update_prices(self, ltps):
        self._ltps.update({k: v for k, v in ltps.items() if v})

    def _order(self, kind, symbol, quantity, price, tag):
        oid = self.db.paper_insert(kind=kind, symbol=symbol, quantity=quantity, price=price,
                                   status=COMPLETE, created_date=today_ist(), tag=tag)
        log.info("[PAPER] %s %s x%d @ %.2f → %s", kind, symbol, quantity, price, oid)
        return oid

    def place_buy_limit(self, symbol, quantity, price, tag):
        return self._order("BUY", symbol, quantity, price, tag)

    def place_sell_limit(self, symbol, quantity, price, tag):
        return self._order("SELL", symbol, quantity, price, tag)

    def order_status(self, order_id):
        po = self.db.paper_get(order_id)
        if po is None:
            return OrderResult(UNKNOWN)
        return OrderResult(po.status, po.quantity, po.price)

    def find_orders_by_tag(self, tag):
        return [PlacedOrder(p.id, p.symbol, p.quantity, p.price)
                for p in self.db.paper_by_tag(tag, "BUY")]

    def place_gtt_sell(self, symbol, quantity, trigger_price, limit_price, last_price):
        gid = self.db.paper_insert(kind="GTT", symbol=symbol, quantity=quantity,
                                   price=limit_price, trigger_price=trigger_price,
                                   status="ACTIVE", created_date=today_ist())
        log.info("[PAPER] GTT SELL %s x%d @ %.2f → %s", symbol, quantity, limit_price, gid)
        return gid

    def gtt_result(self, gtt_id):
        po = self.db.paper_get(gtt_id)
        if po is None or po.kind != "GTT":
            return GTTResult(GTT_GONE, detail="paper GTT not found")
        if po.status == "TRIGGERED":
            return GTTResult(GTT_FILLED, po.id, po.price)
        ltp = self._ltps.get(po.symbol)
        if ltp is not None and ltp >= (po.trigger_price or po.price):
            self.db.paper_set_status(po.id, "TRIGGERED")
            return GTTResult(GTT_FILLED, po.id, po.price, detail=f"paper trigger at LTP {ltp:.2f}")
        return GTTResult(GTT_ACTIVE)

    def holdings_qty(self):
        return None

    def available_cash(self):
        return None
