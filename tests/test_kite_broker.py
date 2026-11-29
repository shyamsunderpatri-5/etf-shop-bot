from unittest.mock import MagicMock

import pytest
from kiteconnect import KiteConnect
from kiteconnect import exceptions as kex

from etf_bot.broker import (
    CANCELLED,
    COMPLETE,
    GTT_ACTIVE,
    GTT_FAILED,
    GTT_FILLED,
    GTT_GONE,
    GTT_SELL_PENDING,
    OPEN,
    REJECTED,
    UNKNOWN,
    KiteBroker,
    normalise_status,
)


@pytest.fixture
def kite():
    k = MagicMock()
    for name in ("VARIETY_REGULAR", "PRODUCT_CNC", "ORDER_TYPE_LIMIT", "VALIDITY_DAY",
                 "TRANSACTION_TYPE_BUY", "TRANSACTION_TYPE_SELL", "GTT_TYPE_SINGLE"):
        setattr(k, name, getattr(KiteConnect, name))
    return k


def test_buy_is_cnc_limit_never_market(kite):
    kite.place_order.return_value = 2511300001
    oid = KiteBroker(kite).place_buy_limit("ITBEES", 73, 34.05, "ETFSHOP20261130")
    assert oid == "2511300001"
    kw = kite.place_order.call_args.kwargs
    assert kw["order_type"] == "LIMIT" and kw["product"] == "CNC"
    assert kw["transaction_type"] == "BUY" and kw["exchange"] == "NSE"
    assert kw["price"] == 34.05 and kw["quantity"] == 73 and kw["tag"] == "ETFSHOP20261130"


def test_gtt_payload(kite):
    kite.place_gtt.return_value = {"trigger_id": 123}
    gid = KiteBroker(kite).place_gtt_sell("ITBEES", 73, 36.1, 36.1, 34.05)
    assert gid == "123"
    kw = kite.place_gtt.call_args.kwargs
    assert kw["trigger_type"] == "single"
    assert kw["trigger_values"] == [36.1]
    assert kw["last_price"] == 34.05
    (o,) = kw["orders"]
    assert o["transaction_type"] == "SELL" and o["product"] == "CNC"
    assert o["order_type"] == "LIMIT" and o["price"] == 36.1 and o["quantity"] == 73


@pytest.mark.parametrize("raw,norm", [
    ("COMPLETE", COMPLETE), ("OPEN", OPEN), ("TRIGGER PENDING", OPEN),
    ("CANCELLED", CANCELLED), ("CANCELLED AMO", CANCELLED), ("REJECTED", REJECTED),
    ("", UNKNOWN), (None, UNKNOWN),
])
def test_normalise_status(raw, norm):
    assert normalise_status(raw) == norm


def test_order_status_uses_last_history_entry(kite):
    kite.order_history.return_value = [
        {"status": "OPEN", "filled_quantity": 0},
        {"status": "COMPLETE", "filled_quantity": 73, "average_price": 34.02},
    ]
    r = KiteBroker(kite).order_status("1")
    assert r.status == COMPLETE and r.filled_qty == 73 and r.avg_price == 34.02


def _triggered(order_id="S1", status="success", price=36.1):
    return {"status": "triggered", "orders": [{"result": {
        "price": price, "order_result": {"order_id": order_id, "status": status}}}]}


def test_gtt_active(kite):
    kite.get_gtt.return_value = {"status": "active"}
    assert KiteBroker(kite).gtt_result("1").state == GTT_ACTIVE


def test_gtt_triggered_and_filled(kite):
    kite.get_gtt.return_value = _triggered()
    kite.order_history.return_value = [{"status": "COMPLETE", "filled_quantity": 73,
                                        "average_price": 36.15}]
    g = KiteBroker(kite).gtt_result("1")
    assert g.state == GTT_FILLED and g.fill_price == 36.15 and g.sell_order_id == "S1"


def test_gtt_triggered_sell_still_open(kite):
    kite.get_gtt.return_value = _triggered()
    kite.order_history.return_value = [{"status": "OPEN"}]
    assert KiteBroker(kite).gtt_result("1").state == GTT_SELL_PENDING


def test_gtt_triggered_sell_rejected(kite):
    kite.get_gtt.return_value = _triggered()
    kite.order_history.return_value = [{"status": "REJECTED", "status_message": "holdings"}]
    assert KiteBroker(kite).gtt_result("1").state == GTT_FAILED


def test_gtt_triggered_old_order_assumed_filled_at_limit(kite):
    kite.get_gtt.return_value = _triggered(price=36.1)
    kite.order_history.side_effect = kex.InputException("Order not found")
    g = KiteBroker(kite).gtt_result("1")
    assert g.state == GTT_FILLED and g.fill_price == 36.1 and "assumed" in g.detail


def test_gtt_triggered_without_order(kite):
    kite.get_gtt.return_value = {"status": "triggered", "orders": [{"result": {
        "order_result": {"status": "failed", "rejection_reason": "margin"}}}]}
    g = KiteBroker(kite).gtt_result("1")
    assert g.state == GTT_FAILED and "margin" in g.detail


@pytest.mark.parametrize("status", ["cancelled", "deleted", "expired", "disabled", "rejected"])
def test_gtt_gone_states(kite, status):
    kite.get_gtt.return_value = {"status": status}
    assert KiteBroker(kite).gtt_result("1").state == GTT_GONE


def test_gtt_not_found(kite):
    kite.get_gtt.side_effect = kex.InputException("not found")
    assert KiteBroker(kite).gtt_result("1").state == GTT_GONE


def test_holdings_include_t1_and_today_positions(kite):
    kite.holdings.return_value = [{"tradingsymbol": "ITBEES", "quantity": 50, "t1_quantity": 20}]
    kite.positions.return_value = {"net": [
        {"tradingsymbol": "ITBEES", "quantity": 73, "product": "CNC", "exchange": "NSE"},
        {"tradingsymbol": "ITBEES", "quantity": 5, "product": "MIS", "exchange": "NSE"},
    ]}
    assert KiteBroker(kite).holdings_qty() == {"ITBEES": 143}


def test_find_orders_by_tag(kite):
    kite.orders.return_value = [
        {"order_id": "1", "tag": "ETFSHOP20261130", "transaction_type": "BUY",
         "tradingsymbol": "ITBEES", "quantity": 73, "price": 34.05},
        {"order_id": "2", "tag": "OTHER", "transaction_type": "BUY", "tradingsymbol": "X"},
        {"order_id": "3", "tags": ["ETFSHOP20261130"], "transaction_type": "SELL",
         "tradingsymbol": "Y"},
    ]
    found = KiteBroker(kite).find_orders_by_tag("ETFSHOP20261130")
    assert [o.order_id for o in found] == ["1"]


def test_available_cash(kite):
    kite.margins.return_value = {"net": 12345.5, "available": {"live_balance": 1}}
    assert KiteBroker(kite).available_cash() == 12345.5
