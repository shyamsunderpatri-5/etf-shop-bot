from datetime import date

import pytest

from etf_bot.broker import (
    CANCELLED,
    COMPLETE,
    GTT_ACTIVE,
    GTT_FILLED,
    GTT_GONE,
    OPEN,
    GTTResult,
    OrderResult,
    PaperBroker,
)
from etf_bot.constants import LOT_CANCELLED, LOT_CLOSED, LOT_OPEN, LOT_PENDING_BUY
from etf_bot.reconcile import Reconciler

TODAY = date(2026, 11, 30)


class StubBroker(PaperBroker):
    """Paper broker whose order/GTT answers can be scripted per id."""

    is_paper = False

    def __init__(self, db):
        super().__init__(db)
        self.orders: dict[str, OrderResult] = {}
        self.gtts: dict[str, GTTResult] = {}
        self.placed_gtts: list[tuple] = []
        self.placed_sells: list[tuple] = []
        self.holdings: dict[str, int] | None = None

    def order_status(self, order_id):
        return self.orders.get(order_id, OrderResult(OPEN))

    def gtt_result(self, gtt_id):
        return self.gtts.get(gtt_id, GTTResult(GTT_ACTIVE))

    def place_gtt_sell(self, symbol, quantity, trigger_price, limit_price, last_price):
        self.placed_gtts.append((symbol, quantity, trigger_price, limit_price, last_price))
        return f"G{len(self.placed_gtts)}"

    def place_sell_limit(self, symbol, quantity, price, tag):
        self.placed_sells.append((symbol, quantity, price))
        return f"S{len(self.placed_sells)}"

    def holdings_qty(self):
        return self.holdings


@pytest.fixture
def broker(db):
    return StubBroker(db)


@pytest.fixture
def rec(db, broker):
    return Reconciler(db, broker, target_pct=6.0, tick_size=0.05)


def _pending(db, order_id="O1", price=20.05, qty=124, d=TODAY):
    return db.create_lot(symbol="PHARMABEES", quantity=qty, buy_price=price, buy_date=d,
                         status=LOT_PENDING_BUY, buy_order_id=order_id)


def test_buy_fill_opens_lot_and_places_gtt(db, broker, rec):
    lot_id = _pending(db)
    broker.orders["O1"] = OrderResult(COMPLETE, 124, 20.0)
    rep = rec.run(TODAY, {"PHARMABEES": 20.0}, market_open=True)
    lot = db.get_lot(lot_id)
    assert lot.status == LOT_OPEN
    assert lot.buy_price == 20.0           # actual average fill, not the limit
    assert lot.target_price == pytest.approx(21.20)
    assert lot.gtt_id == "G1"
    assert broker.placed_gtts == [("PHARMABEES", 124, 21.20, 21.20, 20.0)]
    assert rep.buys_filled and rep.exit_orders


def test_partial_fill_then_cancel_keeps_filled_qty(db, broker, rec):
    lot_id = _pending(db)
    broker.orders["O1"] = OrderResult(CANCELLED, 50, 20.0)
    rec.run(TODAY, {"PHARMABEES": 20.0}, market_open=True)
    lot = db.get_lot(lot_id)
    assert lot.status == LOT_OPEN and lot.quantity == 50
    assert broker.placed_gtts[0][1] == 50


def test_rejected_buy_frees_slot(db, broker, rec):
    lot_id = _pending(db)
    broker.orders["O1"] = OrderResult("REJECTED", 0, None, "Insufficient funds")
    rep = rec.run(TODAY, {}, market_open=True)
    assert db.get_lot(lot_id).status == LOT_CANCELLED
    assert db.active_slot_count() == 0
    assert "Insufficient funds" in rep.buys_cancelled[0]


def test_stale_pending_buy_warns(db, broker, rec):
    _pending(db, d=date(2026, 11, 27))
    rep = rec.run(TODAY, {}, market_open=True)
    assert any("mark-filled" in w for w in rep.warnings)


def test_gtt_fill_closes_lot_and_books_pnl(db, broker, rec):
    lot_id = db.create_lot(symbol="ITBEES", quantity=73, buy_price=34.0, buy_date=TODAY,
                           status=LOT_OPEN, target_price=36.05)
    db.update_lot(lot_id, gtt_id="G9")
    broker.gtts["G9"] = GTTResult(GTT_FILLED, "S99", 36.05)
    rep = rec.run(TODAY, {"ITBEES": 36.1}, market_open=True)
    lot = db.get_lot(lot_id)
    assert lot.status == LOT_CLOSED
    assert lot.realized_pnl == pytest.approx((36.05 - 34.0) * 73)
    assert db.realized_pnl() == pytest.approx(149.65)
    assert rep.exits[0].pnl == pytest.approx(149.65)
    assert broker.placed_gtts == []  # closed lots get no new GTT


def test_gone_gtt_is_replaced(db, broker, rec):
    lot_id = db.create_lot(symbol="ITBEES", quantity=10, buy_price=34.0, buy_date=TODAY,
                           status=LOT_OPEN, target_price=36.05)
    db.update_lot(lot_id, gtt_id="OLD")
    broker.gtts["OLD"] = GTTResult(GTT_GONE, detail="GTT status 'expired'")
    rep = rec.run(TODAY, {"ITBEES": 33.0}, market_open=True)
    assert db.get_lot(lot_id).gtt_id == "G1"
    assert any("expired" in w for w in rep.warnings)


def test_price_already_at_target_uses_direct_sell(db, broker, rec):
    lot_id = db.create_lot(symbol="ITBEES", quantity=10, buy_price=34.0, buy_date=TODAY,
                           status=LOT_OPEN, target_price=36.05)
    rec.run(TODAY, {"ITBEES": 36.5}, market_open=True)
    assert broker.placed_gtts == []
    assert broker.placed_sells == [("ITBEES", 10, 36.05)]
    assert db.get_lot(lot_id).sell_order_id == "S1"
    # next run: sell filled → closed
    broker.orders["S1"] = OrderResult(COMPLETE, 10, 36.10)
    rec.run(TODAY, {"ITBEES": 36.5}, market_open=True)
    assert db.get_lot(lot_id).status == LOT_CLOSED
    assert db.get_lot(lot_id).realized_pnl == pytest.approx(21.0)


def test_price_at_target_after_hours_only_warns(db, broker, rec):
    db.create_lot(symbol="ITBEES", quantity=10, buy_price=34.0, buy_date=TODAY,
                  status=LOT_OPEN, target_price=36.05)
    rep = rec.run(TODAY, {"ITBEES": 36.5}, market_open=False)
    assert broker.placed_sells == [] and broker.placed_gtts == []
    assert any("near target" in w for w in rep.warnings)


def test_holdings_mismatch_warns(db, broker, rec):
    lot_id = db.create_lot(symbol="ITBEES", quantity=10, buy_price=34.0, buy_date=TODAY,
                           status=LOT_OPEN)
    db.update_lot(lot_id, gtt_id="G1")
    broker.holdings = {"ITBEES": 4}
    rep = rec.run(TODAY, {"ITBEES": 34.0}, market_open=True)
    assert any("Holdings mismatch ITBEES" in w for w in rep.warnings)


def test_one_bad_lot_does_not_block_others(db, broker, rec, monkeypatch):
    _pending(db, order_id="BAD")
    good = _pending(db, order_id="GOOD")
    broker.orders["GOOD"] = OrderResult(COMPLETE, 124, 20.0)
    orig = broker.order_status

    def flaky(oid):
        if oid == "BAD":
            raise ConnectionError("timeout")
        return orig(oid)

    monkeypatch.setattr(broker, "order_status", flaky)
    rep = rec.run(TODAY, {"PHARMABEES": 20.0}, market_open=True)
    assert db.get_lot(good).status == LOT_OPEN
    assert any("timeout" in w for w in rep.warnings)


def test_paper_broker_gtt_triggers_on_price(db):
    pb = PaperBroker(db)
    r = Reconciler(db, pb, 6.0, 0.05)
    lot_id = db.create_lot(symbol="ITBEES", quantity=10, buy_price=34.0, buy_date=TODAY,
                           status=LOT_OPEN)
    r.run(TODAY, {"ITBEES": 34.0}, market_open=True)
    assert db.get_lot(lot_id).gtt_id.startswith("PAPER-")
    r.run(TODAY, {"ITBEES": 35.0}, market_open=True)
    assert db.get_lot(lot_id).status == LOT_OPEN
    rep = r.run(TODAY, {"ITBEES": 36.10}, market_open=True)
    lot = db.get_lot(lot_id)
    assert lot.status == LOT_CLOSED and lot.sell_price == pytest.approx(36.05)
    assert rep.exits[0].pnl == pytest.approx(20.5)
