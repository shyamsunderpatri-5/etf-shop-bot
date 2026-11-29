import pytest

from etf_bot.ranking import ETFSnapshot, rank_etfs


def test_ranks_by_deepest_fall_first(snapshots):
    r = rank_etfs(snapshots)
    assert [x.symbol for x in r] == ["PHARMABEES", "ITBEES", "METALIETF", "NIFTYBEES", "GOLDBEES"]
    assert [x.rank for x in r] == [1, 2, 3, 4, 5]
    assert r[0].fall_pct == pytest.approx(20.0)
    assert r[1].fall_pct == pytest.approx(15.0)


def test_ltp_above_high_counts_as_zero_fall():
    r = rank_etfs([ETFSnapshot("A", 110.0, 100.0), ETFSnapshot("B", 90.0, 100.0)])
    assert r[0].symbol == "B"
    assert r[1].symbol == "A"
    assert r[1].fall_pct == 0.0
    assert r[1].high_52w == 110.0


def test_invalid_rows_are_skipped():
    r = rank_etfs([
        ETFSnapshot("BAD1", 0.0, 100.0),
        ETFSnapshot("BAD2", 50.0, float("nan")),
        ETFSnapshot("BAD3", -5.0, 100.0),
        ETFSnapshot("OK", 50.0, 100.0),
    ])
    assert [x.symbol for x in r] == ["OK"]


def test_ties_are_deterministic():
    r = rank_etfs([ETFSnapshot("ZED", 90, 100), ETFSnapshot("ALPHA", 45, 50)])
    assert [x.symbol for x in r] == ["ALPHA", "ZED"]


def test_empty():
    assert rank_etfs([]) == []
