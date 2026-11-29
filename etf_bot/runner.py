"""Daily orchestration: reconcile → rank → decide → buy (idempotent) → GTT → notify."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable

from .broker import Broker
from .config import Settings
from .constants import (
    ACTIVE_LOT_STATES,
    BUY_ALLOWED_RUN_STATES,
    LOT_OPEN,
    LOT_PENDING_BUY,
    RUN_FAILED,
    RUN_NO_BUY,
    RUN_ORDER_PENDING,
    RUN_ORDER_PLACED,
)
from .db import Database
from .market_calendar import is_market_hours, is_order_window
from .notifier import TelegramNotifier, build_summary
from .ranking import ETFSnapshot, RankedETF, rank_etfs
from .reconcile import Reconciler, ReconcileReport
from .strategy import Decision, StrategyParams, decide
from .utils import now_ist, order_tag

log = logging.getLogger(__name__)


@dataclass
class RunOutcome:
    run_date: date
    mode: str
    kind: str = "daily"
    ranked: list[RankedETF] = field(default_factory=list)
    decision: Decision | None = None
    order_id: str | None = None
    lot_id: int | None = None
    skipped_reason: str | None = None
    report: ReconcileReport = field(default_factory=ReconcileReport)
    slots_used: int = 0
    total_slots: int = 40
    slot_amount: float = 0.0
    realized_pnl: float = 0.0
    held_counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class DailyRunner:
    def __init__(self, cfg: Settings, db: Database, broker: Broker, market_data,
                 notifier: TelegramNotifier | None = None,
                 clock: Callable[[], datetime] = now_ist,
                 sleep: Callable[[float], None] = time.sleep, poll_interval: float = 5.0):
        self.cfg = cfg
        self.db = db
        self.broker = broker
        self.md = market_data
        self.notifier = notifier
        self.clock = clock
        self.sleep = sleep
        self.poll_interval = poll_interval
        self.params = StrategyParams.from_settings(cfg)
        self.reconciler = Reconciler(db, broker, cfg.target_profit_pct, cfg.tick_size)
        self._ltps: dict[str, float] = {}

    # ---- public entry points --------------------------------------------------------------
    def run(self, ignore_market_hours: bool = False) -> RunOutcome:
        now = self.clock()
        today = now.date()
        out = RunOutcome(run_date=today, mode=self.cfg.mode, total_slots=self.cfg.total_slots)
        self.db.begin_run(today)
        try:
            snaps, warnings = self.md.get_snapshots(self.cfg.watchlist)
        except Exception as exc:
            self.db.update_run(today, message=f"market data error: {exc}")
            raise
        out.warnings.extend(warnings)
        self._ltps = {s.symbol: s.ltp for s in snaps}
        out.report = self.reconciler.run(today, self._ltps, self._market_open(now))
        out.ranked = rank_etfs(snaps)
        self._save_quotes(snaps, out.ranked)
        self._buy_step(now, out, ignore_market_hours)
        self._portfolio_stats(out)
        self._save_snapshot(out)
        self._notify(out)
        return out

    def reconcile_only(self) -> RunOutcome:
        now = self.clock()
        out = RunOutcome(run_date=now.date(), mode=self.cfg.mode, kind="reconcile",
                         total_slots=self.cfg.total_slots)
        try:
            snaps, warnings = self.md.get_snapshots(self.cfg.watchlist)
            out.warnings.extend(warnings)
            self._ltps = {s.symbol: s.ltp for s in snaps}
            out.ranked = rank_etfs(snaps)
            self._save_quotes(snaps, out.ranked)
        except Exception as exc:
            out.warnings.append(f"Market data unavailable ({exc}); reconciling without LTPs")
            self._ltps = {}
        out.report = self.reconciler.run(out.run_date, self._ltps, self._market_open(now))
        self._portfolio_stats(out)
        self._save_snapshot(out)
        self._notify(out)
        return out

    # ---- buy step -------------------------------------------------------------------------
    def _buy_step(self, now: datetime, out: RunOutcome, ignore_market_hours: bool) -> None:
        today = now.date()
        row = self.db.get_run(today) or {}
        if row.get("status") == RUN_ORDER_PENDING:
            if self._recover_pending(today, out):
                return
            row = self.db.get_run(today) or {}

        status = row.get("status")
        if status not in BUY_ALLOWED_RUN_STATES:
            extra = f", order {row['order_id']}" if row.get("order_id") else ""
            out.skipped_reason = f"Buy step already done today ({status}{extra}); no new order"
            return
        if not self.broker.is_paper and not ignore_market_hours and not is_order_window(now):
            out.skipped_reason = (f"Outside order window 09:15–15:25 IST "
                                  f"({now:%H:%M}); no order placed")
            return
        if not out.ranked:
            out.skipped_reason = "No market data; no order placed (re-run allowed)"
            return

        lots_by_symbol = self.db.active_lots_by_symbol()
        held = {s: [l.buy_price for l in lots] for s, lots in lots_by_symbol.items()}
        slots_used = sum(len(v) for v in lots_by_symbol.values())
        capital = self._effective_capital()
        slot_amount = round(capital / self.cfg.total_slots, 2)
        invested = sum(l.cost for lots in lots_by_symbol.values() for l in lots)
        free_capital = capital - invested

        d = decide(out.ranked, held, slots_used, slot_amount, self.params, free_capital)
        out.decision = d
        log.info("Decision: %s", d)
        if not d.is_buy:
            self.db.update_run(today, status=RUN_NO_BUY, decision=d.to_json(), message=d.reason)
            return

        cash = self.broker.available_cash()
        if cash is not None and cash < d.order_value:
            msg = (f"Insufficient broker funds: need {d.order_value:.2f}, "
                   f"available {cash:.2f}. Add funds and re-run today.")
            self.db.update_run(today, message=msg)  # stays STARTED → retryable
            out.skipped_reason = msg
            return

        if not self.db.claim_buy(today, d.to_json()):
            out.skipped_reason = "Another process already claimed today's buy"
            return
        self._place_buy(today, d, out)

    def _place_buy(self, today: date, d: Decision, out: RunOutcome) -> None:
        tag = order_tag(today)
        try:
            order_id = self.broker.place_buy_limit(d.symbol, d.quantity, d.limit_price, tag)
        except Exception as exc:
            log.exception("place_order failed")
            try:
                if self._adopt_tagged(today, tag, out):
                    out.warnings.append(f"place_order raised ({exc}) but order was found by tag")
                    return
            except Exception:
                log.exception("tag lookup after failed place_order also failed")
            self.db.update_run(today, status=RUN_FAILED, message=f"place_order failed: {exc}")
            raise

        lot_id = self.db.create_lot(symbol=d.symbol, quantity=d.quantity, buy_price=d.limit_price,
                                    buy_date=today, status=LOT_PENDING_BUY, buy_order_id=order_id,
                                    notes=d.reason)
        self.db.update_run(today, status=RUN_ORDER_PLACED, order_id=order_id, lot_id=lot_id,
                           message=d.reason)
        out.order_id, out.lot_id = order_id, lot_id
        self._await_fill(order_id)
        out.report.merge(self.reconciler.run(today, self._ltps, market_open=True))

    def _await_fill(self, order_id: str) -> None:
        if self.broker.is_paper:
            return
        deadline = time.monotonic() + self.cfg.order_fill_timeout_sec
        while True:
            try:
                res = self.broker.order_status(order_id)
                if res.is_terminal:
                    log.info("Order %s is %s", order_id, res.status)
                    return
            except Exception as exc:
                log.warning("order_status(%s) failed while polling: %s", order_id, exc)
            if time.monotonic() >= deadline:
                log.info("Order %s not filled within %ss; reconcile will pick it up",
                         order_id, self.cfg.order_fill_timeout_sec)
                return
            self.sleep(self.poll_interval)

    def _recover_pending(self, today: date, out: RunOutcome) -> bool:
        """A previous run crashed after claiming the buy. Adopt its order if it reached Kite."""
        tag = order_tag(today)
        if self._adopt_tagged(today, tag, out):
            out.warnings.append("Recovered today's buy order from a previous interrupted run")
            return True
        self.db.update_run(today, status=RUN_FAILED,
                           message="Interrupted run had no order at broker; retrying")
        return False

    def _adopt_tagged(self, today: date, tag: str, out: RunOutcome) -> bool:
        orders = self.broker.find_orders_by_tag(tag)
        if not orders:
            return False
        o = orders[0]
        lot = self.db.lot_by_buy_order(o.order_id)
        lot_id = lot.id if lot else self.db.create_lot(
            symbol=o.symbol, quantity=o.quantity, buy_price=o.price, buy_date=today,
            status=LOT_PENDING_BUY, buy_order_id=o.order_id, notes="adopted by tag")
        self.db.update_run(today, status=RUN_ORDER_PLACED, order_id=o.order_id, lot_id=lot_id)
        out.order_id, out.lot_id = o.order_id, lot_id
        out.skipped_reason = f"Today's order {o.order_id} ({o.symbol}) already exists"
        out.report.merge(self.reconciler.run(today, self._ltps, market_open=True))
        return True

    # ---- helpers --------------------------------------------------------------------------
    def _market_open(self, now: datetime) -> bool:
        return self.broker.is_paper or is_market_hours(now)

    def _effective_capital(self) -> float:
        extra = self.db.realized_pnl() if self.cfg.compound_profits else 0.0
        return self.cfg.total_capital + extra

    def _portfolio_stats(self, out: RunOutcome) -> None:
        lots = self.db.active_lots_by_symbol()
        out.held_counts = {s: len(v) for s, v in lots.items()}
        out.slots_used = sum(out.held_counts.values())
        out.realized_pnl = self.db.realized_pnl()
        out.slot_amount = round(self._effective_capital() / self.cfg.total_slots, 2)

    def _save_quotes(self, snaps: list[ETFSnapshot], ranked: list[RankedETF]) -> None:
        """Dashboard-only write: must never block or abort the trading path."""
        if not ranked:
            return
        src_by_sym = {s.symbol: s.ltp_source for s in snaps}
        try:
            self.db.save_latest_quotes([
                {
                    "symbol": r.symbol,
                    "ltp": r.ltp,
                    "high_52w": r.high_52w,
                    "fall_pct": r.fall_pct,
                    "rank": r.rank,
                    "ltp_source": src_by_sym.get(r.symbol, "unknown"),
                }
                for r in ranked
            ])
        except Exception:
            log.exception("Saving latest quotes failed (dashboard only; run continues)")

    def _save_snapshot(self, out: RunOutcome) -> None:
        """Dashboard-only write: must never abort a run (an order may already be placed)."""
        try:
            self._write_snapshot(out)
        except Exception:
            log.exception("Saving portfolio snapshot failed (dashboard only; run continues)")

    def _write_snapshot(self, out: RunOutcome) -> None:
        # Today's LTPs win; stored quotes fill symbols missing from a partial feed.
        ltps = {**self.db.latest_ltps(), **(self._ltps or {})}
        active = self.db.lots(ACTIVE_LOT_STATES)
        invested = round(sum(l.cost for l in active), 2)
        market_value = 0.0
        for lot in active:
            if lot.status == LOT_OPEN:
                market_value += lot.quantity * ltps.get(lot.symbol, lot.buy_price)
            else:
                market_value += lot.cost
        market_value = round(market_value, 2)
        unrealized_pnl = round(market_value - invested, 2)
        realized_pnl = round(out.realized_pnl, 2)
        charges = round(self.db.total_charges(), 2)  # every rupee of charges actually paid
        cash = round(self.cfg.total_capital + realized_pnl - charges - invested, 2)
        total_equity = round(self.cfg.total_capital + realized_pnl - charges + unrealized_pnl, 2)
        self.db.save_portfolio_snapshot(
            out.run_date,
            total_capital=self.cfg.total_capital,
            invested=invested,
            market_value=market_value,
            cash=cash,
            realized_pnl=realized_pnl,
            unrealized_pnl=unrealized_pnl,
            total_equity=total_equity,
            slots_used=out.slots_used,
            total_slots=self.cfg.total_slots,
        )

    def _notify(self, out: RunOutcome) -> None:
        if not self.notifier:
            return
        try:
            self.notifier.send(build_summary(out))
        except Exception:
            log.exception("Telegram notification failed")
