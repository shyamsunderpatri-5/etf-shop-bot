import pytest

from etf_bot.strategy import BUY, NONE, StrategyParams, averaging_threshold, decide

from .conftest import ranked

P = StrategyParams()  # 40 slots, 6 per ETF, 3% gap, top 3, 0.1% buffer, 0.05 tick
SLOT = 2500.0

RANKED = ranked(("PHARMABEES", 20.0, 20.0), ("ITBEES", 34.0, 15.0),
                ("METALIETF", 9.0, 10.0), ("NIFTYBEES", 270.0, 3.5))


class TestPriority1:
    def test_picks_top_ranked_when_nothing_held(self):
        d = decide(RANKED, {}, 0, SLOT, P)
        assert d.action == BUY and d.symbol == "PHARMABEES" and d.priority == 1
        assert d.quantity == 125  # floor(2500 / 20)
        assert d.limit_price == pytest.approx(20.05)  # 20.02 rounded up to tick

    def test_skips_held_and_picks_next_unheld_in_top3(self):
        d = decide(RANKED, {"PHARMABEES": [21.0]}, 1, SLOT, P)
        assert d.symbol == "ITBEES" and d.priority == 1

    def test_p1_is_limited_to_top_n(self):
        # Top-3 all held, NIFTYBEES (#4) is unheld but must NOT be picked by P1.
        held = {"PHARMABEES": [20.2], "ITBEES": [34.1], "METALIETF": [9.05]}
        d = decide(RANKED, held, 3, SLOT, P)
        assert d.action == NONE
        assert "NIFTYBEES" not in (d.symbol or "")

    def test_p1_preferred_over_averaging(self):
        # PHARMABEES qualifies for averaging, but ITBEES (#2) is unheld → P1 wins.
        d = decide(RANKED, {"PHARMABEES": [25.0], "METALIETF": [9.5]}, 2, SLOT, P)
        assert d.symbol == "ITBEES" and d.priority == 1


class TestAveragingGap:
    BASE = {"ITBEES": [34.0], "METALIETF": [9.0]}

    def test_exactly_three_percent_below_qualifies(self):
        last = 20.0 / 0.97  # LTP 20.0 is exactly 3.0% below
        d = decide(RANKED, {**self.BASE, "PHARMABEES": [last]}, 3, SLOT, P)
        assert d.action == BUY and d.symbol == "PHARMABEES" and d.priority == 2
        assert d.reference_price == pytest.approx(last)

    def test_two_point_nine_percent_does_not_qualify(self):
        last = 20.0 / 0.971  # only 2.9% below
        d = decide(RANKED, {**self.BASE, "PHARMABEES": [last]}, 3, SLOT, P)
        assert d.action == NONE
        assert "need ≥3%" in d.reason

    def test_uses_most_recent_lifo_price_not_first(self):
        # First buy 25 (20% above LTP) but most recent buy 20.3 (only 1.5% above) → no buy.
        d = decide(RANKED, {**self.BASE, "PHARMABEES": [25.0, 20.3]}, 4, SLOT, P)
        assert d.action == NONE
        # Reverse order: most recent 25.0 → qualifies.
        d = decide(RANKED, {**self.BASE, "PHARMABEES": [20.3, 25.0]}, 4, SLOT, P)
        assert d.action == BUY and d.symbol == "PHARMABEES"

    def test_picks_deepest_fallen_qualifying_among_top3(self):
        held = {"PHARMABEES": [20.2], "ITBEES": [36.0], "METALIETF": [10.0]}
        d = decide(RANKED, held, 3, SLOT, P)
        assert d.symbol == "ITBEES" and d.priority == 2  # PHARMABEES gap only 1%

    def test_threshold_helper(self):
        assert averaging_threshold(100.0, 3.0) == pytest.approx(97.0)


class TestSlotCaps:
    def test_six_slot_cap_blocks_averaging(self):
        held = {"PHARMABEES": [30.0] * 6, "ITBEES": [34.0], "METALIETF": [9.0]}
        d = decide(RANKED, held, 8, SLOT, P)
        assert d.action == NONE
        assert "6-slot cap" in d.reason

    def test_six_slot_cap_falls_through_to_next_qualifier(self):
        held = {"PHARMABEES": [30.0] * 6, "ITBEES": [40.0], "METALIETF": [9.0]}
        d = decide(RANKED, held, 8, SLOT, P)
        assert d.symbol == "ITBEES" and d.priority == 2

    def test_five_slots_still_allows_averaging(self):
        held = {"PHARMABEES": [30.0] * 5, "ITBEES": [34.0], "METALIETF": [9.0]}
        d = decide(RANKED, held, 7, SLOT, P)
        assert d.symbol == "PHARMABEES"

    def test_custom_cap(self):
        p = StrategyParams(max_slots_per_etf=2)
        held = {"PHARMABEES": [30.0, 30.0], "ITBEES": [34.0], "METALIETF": [9.0]}
        assert decide(RANKED, held, 4, SLOT, p).action == NONE

    def test_all_40_slots_used(self):
        d = decide(RANKED, {}, 40, SLOT, P)
        assert d.action == NONE and "All 40 slots" in d.reason


class TestQuantityAndCash:
    def test_quantity_is_floor(self):
        d = decide(ranked(("X", 33.33, 10.0)), {}, 0, SLOT, P)
        assert d.quantity == 75  # 2500 / 33.33 = 75.007

    def test_ltp_above_slot_amount(self):
        d = decide(ranked(("X", 3000.0, 10.0)), {}, 0, SLOT, P)
        assert d.action == NONE and "exceeds slot amount" in d.reason

    def test_insufficient_free_capital(self):
        d = decide(RANKED, {}, 0, SLOT, P, available_cash=1000.0)
        assert d.action == NONE and "Slot cash exhausted" in d.reason

    def test_order_value(self):
        d = decide(RANKED, {}, 0, SLOT, P)
        assert d.order_value == pytest.approx(125 * 20.05)

    def test_empty_ranking(self):
        assert decide([], {}, 0, SLOT, P).action == NONE
