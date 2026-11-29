from datetime import datetime, timedelta

import pytest

from etf_bot.broker import COMPLETE, OPEN, OrderResult, PaperBroker
from etf_bot.config import Settings
from etf_bot.constants import (
    IST,
    LOT_CLOSED,
    LOT_OPEN,
    LOT_PENDING_BUY,
    RUN_FAILED,
    RUN_NO_BUY,
    RUN_ORDER_PLACED,
)
from etf_bot.runner import DailyRunner
from etf_bot.utils import order_tag

from .conftest import FakeMarketData, FakeNotifier


def make_runner(cfg, db, snapshots, now, broker=None):
    md = FakeMarketData(snapshots)
    notifier = FakeNotifier()
    runner = DailyRunner(cfg, db, broker or PaperBroker(db), md, notifier,
                         clock=lambda: now, sleep=lambda s: None)
    return runner, md, notifier


def test_paper_run_buys_top_ranked_and_places_gtt(cfg, db, snapshots, market_time):
    runner, _, notifier = make_runner(cfg, db, snapshots, market_time)
    out = runner.run()
    assert out.decision.symbol == "PHARMABEES" and out.decision.priority == 1
    assert out.order_id.startswith("PAPER-")
    (lot,) = db.lots()
    assert lot.status == LOT_OPEN and lot.quantity == 125
    assert lot.buy_price == pytest.approx(20.05)
    assert lot.target_price == pytest.approx(21.30)  # 20.05 * 1.06 = 21.253 → up 21.30
    assert lot.gtt_id is not None
    assert db.get_run(market_time.date())["status"] == RUN_ORDER_PLACED
    msg = notifier.messages[-1]
    assert "PHARMABEES" in msg and "Slots <b>1/40</b>" in msg and "GTT SELL" in msg


def test_second_run_same_day_places_no_duplicate(cfg, db, snapshots, market_time):
    runner, _, notifier = make_runner(cfg, db, snapshots, market_time)
    runner.run()
    out2 = runner.run()
    assert out2.order_id is None
    assert "already done" in out2.skipped_reason
    assert len(db.lots()) == 1
    assert len(db.paper_by_tag(order_tag(market_time.date()))) == 1
    assert len(notifier.messages) == 2


def test_next_day_buys_next_unheld_etf(cfg, db, snapshots, market_time):
    runner, _, _ = make_runner(cfg, db, snapshots, market_time)
    runner.run()
    runner.clock = lambda: market_time + timedelta(days=1)
    out = runner.run()
    assert out.decision.symbol == "ITBEES"
    assert db.active_slot_count() == 2


def test_no_buy_records_reason(cfg, db, snapshots, market_time):
    for sym, price in (("PHARMABEES", 20.1), ("ITBEES", 34.1), ("METALIETF", 9.05)):
        db.create_lot(symbol=sym, quantity=10, buy_price=price, buy_date=market_time.date(),
                      status=LOT_OPEN)
    runner, _, _ = make_runner(cfg, db, snapshots, market_time)
    out = runner.run()
    assert out.decision.action == "NONE"
    row = db.get_run(market_time.date())
    assert row["status"] == RUN_NO_BUY and "need ≥3%" in row["message"]


def test_profit_recycled_into_slot_size(cfg, db, snapshots, market_time):
    lot = db.create_lot(symbol="GOLDBEES", quantity=10, buy_price=100, buy_date=market_time.date(),
                        status=LOT_CLOSED)
    db.update_lot(lot, realized_pnl=4000.0)
    runner, _, _ = make_runner(cfg, db, snapshots, market_time)
    out = runner.run()
    assert out.slot_amount == pytest.approx(104_000 / 40)
    assert out.decision.quantity == 130  # floor(2600 / 20)


def test_gtt_exit_frees_slot_and_books_pnl(cfg, db, snapshots, market_time):
    runner, md, _ = make_runner(cfg, db, snapshots, market_time)
    runner.run()
    md.set_ltp("PHARMABEES", 21.20)  # below 21.30 target → still open
    assert runner.reconcile_only().report.exits == []
    md.set_ltp("PHARMABEES", 21.35)  # crosses target
    out = runner.reconcile_only()
    assert out.report.exits and out.report.exits[0].pnl == pytest.approx((21.30 - 20.05) * 125)
    assert db.active_slot_count() == 0
    assert out.realized_pnl == pytest.approx(156.25)


class LiveLikeBroker(PaperBroker):
    """Behaves like a live broker: not paper, order fills on second poll."""

    is_paper = False

    def __init__(self, db, cash=1e9, fail_place=False, leave_order=False):
        super().__init__(db)
        self.cash = cash
        self.fail_place = fail_place
        self.leave_order = leave_order
        self.polls = 0

    def place_buy_limit(self, symbol, quantity, price, tag):
        oid = super().place_buy_limit(symbol, quantity, price, tag)
        if self.fail_place:
            raise ConnectionError("read timeout after send")
        return oid

    def order_status(self, order_id):
        self.polls += 1
        if self.polls < 2:
            return OrderResult(OPEN)
        return super().order_status(order_id)

    def available_cash(self):
        return self.cash

    def holdings_qty(self):
        return None


def test_live_outside_order_window_skips_and_stays_retryable(db, snapshots):
    cfg = Settings(dry_run=False, order_fill_timeout_sec=0)
    evening = datetime(2026, 11, 30, 16, 0, tzinfo=IST)
    runner, _, _ = make_runner(cfg, db, snapshots, evening, broker=LiveLikeBroker(db))
    out = runner.run()
    assert "Outside order window" in out.skipped_reason
    assert db.buy_allowed(evening.date())
    assert db.lots() == []


def test_live_insufficient_funds_stays_retryable(db, snapshots, market_time):
    cfg = Settings(dry_run=False, order_fill_timeout_sec=0)
    runner, _, _ = make_runner(cfg, db, snapshots, market_time, broker=LiveLikeBroker(db, cash=10))
    out = runner.run()
    assert "Insufficient broker funds" in out.skipped_reason
    assert db.buy_allowed(market_time.date())


def test_live_polls_until_fill_then_places_gtt(db, snapshots, market_time):
    cfg = Settings(dry_run=False, order_fill_timeout_sec=60)
    broker = LiveLikeBroker(db)
    runner, _, _ = make_runner(cfg, db, snapshots, market_time, broker=broker)
    out = runner.run()
    (lot,) = db.lots()
    assert lot.status == LOT_OPEN and lot.gtt_id
    assert broker.polls >= 2
    assert out.order_id


def test_place_order_exception_adopts_order_found_by_tag(db, snapshots, market_time):
    cfg = Settings(dry_run=False, order_fill_timeout_sec=0)
    broker = LiveLikeBroker(db, fail_place=True)
    runner, _, _ = make_runner(cfg, db, snapshots, market_time, broker=broker)
    out = runner.run()
    assert out.order_id is not None
    assert db.get_run(market_time.date())["status"] == RUN_ORDER_PLACED
    assert len(db.lots()) == 1


def test_crash_after_claim_recovers_without_duplicate(db, snapshots, market_time):
    cfg = Settings(dry_run=False, order_fill_timeout_sec=0)
    broker = LiveLikeBroker(db)
    today = market_time.date()
    # Simulate: previous process claimed the buy, order reached the broker, then crashed.
    db.begin_run(today)
    assert db.claim_buy(today, "{}")
    broker.place_buy_limit("PHARMABEES", 125, 20.05, order_tag(today))
    runner, _, _ = make_runner(cfg, db, snapshots, market_time, broker=broker)
    out = runner.run()
    assert len(db.paper_by_tag(order_tag(today))) == 1  # no second order
    assert out.lot_id is not None
    assert db.get_run(today)["status"] == RUN_ORDER_PLACED


def test_crash_after_claim_without_order_retries(db, snapshots, market_time):
    cfg = Settings(dry_run=False, order_fill_timeout_sec=0)
    broker = LiveLikeBroker(db)
    today = market_time.date()
    db.begin_run(today)
    assert db.claim_buy(today, "{}")
    runner, _, _ = make_runner(cfg, db, snapshots, market_time, broker=broker)
    out = runner.run()
    assert out.order_id is not None
    assert len(db.paper_by_tag(order_tag(today))) == 1


def test_market_data_failure_raises_and_allows_retry(cfg, db, market_time):
    md = FakeMarketData(error=RuntimeError("yahoo down"))
    runner = DailyRunner(cfg, db, PaperBroker(db), md, FakeNotifier(), clock=lambda: market_time)
    with pytest.raises(RuntimeError):
        runner.run()
    assert db.buy_allowed(market_time.date())


def test_pending_lot_counts_toward_slots_and_lifo(cfg, db, snapshots, market_time):
    # A pending (unfilled) buy of PHARMABEES still occupies a slot → P1 moves on.
    db.create_lot(symbol="PHARMABEES", quantity=10, buy_price=20.0, buy_date=market_time.date(),
                  status=LOT_PENDING_BUY, buy_order_id="PAPER-999")
    runner, _, _ = make_runner(cfg, db, snapshots, market_time)
    out = runner.run()
    assert out.decision.symbol == "ITBEES"
