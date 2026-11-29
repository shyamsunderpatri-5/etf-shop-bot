from datetime import date

import pytest

from etf_bot.constants import (
    LOT_CLOSED,
    LOT_OPEN,
    LOT_PENDING_BUY,
    RUN_FAILED,
    RUN_NO_BUY,
    RUN_ORDER_PENDING,
    RUN_ORDER_PLACED,
    RUN_STARTED,
)
from etf_bot.db import Database

D = date(2026, 11, 30)


def test_begin_run_is_idempotent(db):
    r1 = db.begin_run(D)
    r2 = db.begin_run(D)
    assert r1["status"] == RUN_STARTED
    assert r2["status"] == RUN_STARTED
    assert r2["attempts"] == 2


def test_claim_buy_is_compare_and_set(db):
    db.begin_run(D)
    assert db.buy_allowed(D)
    assert db.claim_buy(D, "{}") is True
    assert db.get_run(D)["status"] == RUN_ORDER_PENDING
    assert db.claim_buy(D, "{}") is False  # second caller loses
    assert not db.buy_allowed(D)


@pytest.mark.parametrize("status,allowed", [
    (RUN_STARTED, True), (RUN_FAILED, True),
    (RUN_NO_BUY, False), (RUN_ORDER_PENDING, False), (RUN_ORDER_PLACED, False),
])
def test_buy_allowed_by_status(db, status, allowed):
    db.begin_run(D)
    db.update_run(D, status=status)
    assert db.buy_allowed(D) is allowed
    assert db.claim_buy(D, "{}") is allowed


def test_claim_buy_across_connections(tmp_path):
    path = tmp_path / "x.db"
    a, b = Database(path, paper=False), Database(path, paper=False)
    a.begin_run(D)
    assert a.claim_buy(D, "{}") is True
    assert b.claim_buy(D, "{}") is False
    a.close()
    b.close()


def test_paper_and_live_are_isolated(tmp_path):
    path = tmp_path / "shared.db"
    live, paper = Database(path, paper=False), Database(path, paper=True)
    paper.create_lot(symbol="ITBEES", quantity=10, buy_price=40, buy_date=D, status=LOT_OPEN)
    paper.begin_run(D)
    paper.update_run(D, status=RUN_ORDER_PLACED)
    assert live.lots() == []
    assert live.buy_allowed(D)
    live.close()
    paper.close()


def test_lifo_order_and_pnl(db):
    a = db.create_lot(symbol="ITBEES", quantity=10, buy_price=40, buy_date=date(2026, 11, 2),
                      status=LOT_OPEN)
    db.create_lot(symbol="ITBEES", quantity=12, buy_price=38, buy_date=date(2026, 11, 20),
                  status=LOT_PENDING_BUY)
    db.create_lot(symbol="GOLDBEES", quantity=5, buy_price=100, buy_date=date(2026, 11, 10),
                  status=LOT_CLOSED)
    lots = db.active_lots_by_symbol()
    assert [l.buy_price for l in lots["ITBEES"]] == [40, 38]  # last = most recent
    assert "GOLDBEES" not in lots
    assert db.active_slot_count() == 2
    db.update_lot(a, status=LOT_CLOSED, sell_price=42.4, sell_date=D, realized_pnl=24.0)
    assert db.realized_pnl() == pytest.approx(24.0)
    assert db.get_lot(a).sell_date == D


def test_update_rejects_unknown_fields(db):
    lot = db.create_lot(symbol="X", quantity=1, buy_price=1, buy_date=D, status=LOT_OPEN)
    with pytest.raises(ValueError):
        db.update_lot(lot, symbol="Y")
    with pytest.raises(ValueError):
        db.update_run(D, run_date="2020-01-01")


def test_kv(db):
    assert db.kv_get("k") is None
    db.kv_set("k", {"date": "2026-11-30", "token": "abc"})
    db.kv_set("k", {"date": "2026-12-01", "token": "def"})
    assert db.kv_get("k")["token"] == "def"
