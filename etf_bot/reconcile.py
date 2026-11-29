"""Sync local lot state with the broker: buy fills, exit placement (GTT), exit fills, holdings."""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping

from .broker import (
    CANCELLED,
    COMPLETE,
    GTT_ACTIVE,
    GTT_FILLED,
    GTT_SELL_PENDING,
    REJECTED,
    Broker,
)
from .constants import EXIT_ORDER_TAG, GTT_MIN_TRIGGER_GAP, LOT_CANCELLED, LOT_CLOSED, LOT_OPEN, LOT_PENDING_BUY
from .db import Database, Lot
from .utils import target_price

log = logging.getLogger(__name__)


@dataclass
class ExitFill:
    lot_id: int
    symbol: str
    quantity: int
    buy_price: float
    sell_price: float
    pnl: float


@dataclass
class ReconcileReport:
    buys_filled: list[str] = field(default_factory=list)
    buys_cancelled: list[str] = field(default_factory=list)
    exit_orders: list[str] = field(default_factory=list)
    exits: list[ExitFill] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def merge(self, other: "ReconcileReport") -> "ReconcileReport":
        for name in ("buys_filled", "buys_cancelled", "exit_orders", "exits", "warnings"):
            getattr(self, name).extend(getattr(other, name))
        return self


class Reconciler:
    def __init__(self, db: Database, broker: Broker, target_pct: float, tick_size: float):
        self.db = db
        self.broker = broker
        self.target_pct = target_pct
        self.tick = tick_size

    def run(self, today: date, ltps: Mapping[str, float], market_open: bool) -> ReconcileReport:
        self.broker.update_prices(ltps)
        rep = ReconcileReport()
        self._sync_pending_buys(today, rep)
        self._sync_exits(today, rep)
        self._ensure_exit_orders(today, ltps, market_open, rep)
        self._cross_check_holdings(rep)
        return rep

    # ---- 1. buy fills ----------------------------------------------------------------
    def _sync_pending_buys(self, today: date, rep: ReconcileReport) -> None:
        for lot in self.db.lots([LOT_PENDING_BUY]):
            try:
                self._sync_one_buy(lot, today, rep)
            except Exception as exc:
                log.exception("buy sync failed for lot %s", lot.id)
                rep.warnings.append(f"Lot #{lot.id} {lot.symbol}: buy sync error: {exc}")

    def _sync_one_buy(self, lot: Lot, today: date, rep: ReconcileReport) -> None:
        if not lot.buy_order_id:
            rep.warnings.append(f"Lot #{lot.id} {lot.symbol}: PENDING_BUY without order id")
            return
        res = self.broker.order_status(lot.buy_order_id)
        filled_terminal = res.status in (CANCELLED, REJECTED) and res.filled_qty > 0
        if res.status == COMPLETE or filled_terminal:
            price = res.avg_price or lot.buy_price
            qty = res.filled_qty or lot.quantity
            tgt = target_price(price, self.target_pct, self.tick)
            self.db.update_lot(lot.id, status=LOT_OPEN, buy_price=price, quantity=qty,
                               target_price=tgt)
            note = " (partial fill)" if filled_terminal or qty < lot.quantity else ""
            rep.buys_filled.append(f"{lot.symbol} {qty} @ {price:.2f}{note}")
        elif res.status in (CANCELLED, REJECTED):
            self.db.update_lot(lot.id, status=LOT_CANCELLED, notes=f"{res.status}: {res.message}")
            rep.buys_cancelled.append(f"{lot.symbol} order {lot.buy_order_id} {res.status}"
                                      + (f" ({res.message})" if res.message else ""))
        elif lot.buy_date < today:
            rep.warnings.append(
                f"Lot #{lot.id} {lot.symbol}: buy order {lot.buy_order_id} from {lot.buy_date} "
                f"still {res.status}. Resolve with `mark-filled {lot.id} --price P --qty Q` "
                f"or `mark-cancelled {lot.id}`")

    # ---- 2. exit fills ---------------------------------------------------------------
    def _sync_exits(self, today: date, rep: ReconcileReport) -> None:
        for lot in self.db.lots([LOT_OPEN]):
            try:
                self._sync_one_exit(lot, today, rep)
            except Exception as exc:
                log.exception("exit sync failed for lot %s", lot.id)
                rep.warnings.append(f"Lot #{lot.id} {lot.symbol}: exit sync error: {exc}")

    def _sync_one_exit(self, lot: Lot, today: date, rep: ReconcileReport) -> None:
        if lot.sell_order_id:
            res = self.broker.order_status(lot.sell_order_id)
            if res.status == COMPLETE:
                self._close(lot, res.avg_price or lot.target_price or lot.buy_price, today, rep)
            elif res.status in (CANCELLED, REJECTED):
                self.db.update_lot(lot.id, sell_order_id=None, gtt_id=None)
                rep.warnings.append(f"{lot.symbol} sell order {lot.sell_order_id} {res.status} "
                                    f"{res.message}; exit will be re-placed")
            return
        if not lot.gtt_id:
            return
        g = self.broker.gtt_result(lot.gtt_id)
        if g.state == GTT_ACTIVE:
            return
        if g.state == GTT_SELL_PENDING:
            self.db.update_lot(lot.id, sell_order_id=g.sell_order_id)
            return
        if g.state == GTT_FILLED:
            if g.detail:
                rep.warnings.append(f"{lot.symbol} GTT {lot.gtt_id}: {g.detail}")
            self._close(lot, g.fill_price or lot.target_price or lot.buy_price, today, rep,
                        sell_order_id=g.sell_order_id)
            return
        # FAILED / GONE → clear and re-place in step 3
        self.db.update_lot(lot.id, gtt_id=None)
        rep.warnings.append(f"{lot.symbol} GTT {lot.gtt_id} {g.state}: {g.detail}; re-placing exit")

    def _close(self, lot: Lot, sell_price: float, today: date, rep: ReconcileReport,
               sell_order_id: str | None = None) -> None:
        pnl = round((sell_price - lot.buy_price) * lot.quantity, 2)
        fields = dict(status=LOT_CLOSED, sell_price=sell_price, sell_date=today, realized_pnl=pnl)
        if sell_order_id:
            fields["sell_order_id"] = sell_order_id
        self.db.update_lot(lot.id, **fields)
        rep.exits.append(ExitFill(lot.id, lot.symbol, lot.quantity, lot.buy_price, sell_price, pnl))
        log.info("Lot #%d %s closed: %d @ %.2f → %.2f, P&L %.2f",
                 lot.id, lot.symbol, lot.quantity, lot.buy_price, sell_price, pnl)

    # ---- 3. ensure every OPEN lot has an exit ----------------------------------------
    def _ensure_exit_orders(self, today: date, ltps: Mapping[str, float], market_open: bool,
                            rep: ReconcileReport) -> None:
        for lot in self.db.lots([LOT_OPEN]):
            if lot.gtt_id or lot.sell_order_id:
                continue
            try:
                self._place_exit(lot, ltps, market_open, rep)
            except Exception as exc:
                log.exception("exit placement failed for lot %s", lot.id)
                rep.warnings.append(f"Lot #{lot.id} {lot.symbol}: could not place exit "
                                    f"({exc}); will retry next run")

    def _place_exit(self, lot: Lot, ltps: Mapping[str, float], market_open: bool,
                    rep: ReconcileReport) -> None:
        tgt = lot.target_price or target_price(lot.buy_price, self.target_pct, self.tick)
        ltp = ltps.get(lot.symbol) or lot.buy_price
        if ltp >= tgt * (1 - GTT_MIN_TRIGGER_GAP):
            # A GTT this close to (or past) LTP would be rejected: sell directly instead.
            if not market_open:
                rep.warnings.append(f"{lot.symbol} LTP {ltp:.2f} already near target {tgt:.2f}; "
                                    "sell order will be placed in the next market-hours run")
                return
            oid = self.broker.place_sell_limit(lot.symbol, lot.quantity, tgt, EXIT_ORDER_TAG)
            self.db.update_lot(lot.id, sell_order_id=oid, target_price=tgt)
            rep.exit_orders.append(f"SELL LIMIT {lot.quantity} {lot.symbol} @ ₹{tgt:.2f} "
                                   f"(order {oid})")
            return
        gid = self.broker.place_gtt_sell(lot.symbol, lot.quantity, tgt, tgt, ltp)
        self.db.update_lot(lot.id, gtt_id=gid, target_price=tgt)
        rep.exit_orders.append(f"GTT SELL {lot.quantity} {lot.symbol} @ ₹{tgt:.2f} (id {gid})")

    # ---- 4. holdings cross-check -----------------------------------------------------
    def _cross_check_holdings(self, rep: ReconcileReport) -> None:
        if self.broker.is_paper:
            return
        try:
            held = self.broker.holdings_qty()
        except Exception as exc:
            rep.warnings.append(f"Holdings check skipped: {exc}")
            return
        if held is None:
            return
        expected: dict[str, int] = defaultdict(int)
        for lot in self.db.lots([LOT_OPEN]):
            expected[lot.symbol] += lot.quantity
        for sym, qty in sorted(expected.items()):
            if held.get(sym, 0) < qty:
                rep.warnings.append(f"Holdings mismatch {sym}: Kite {held.get(sym, 0)} < "
                                    f"bot lots {qty}. Was something sold manually?")
