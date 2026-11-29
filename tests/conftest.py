from __future__ import annotations

from datetime import datetime

import pytest

from etf_bot.config import Settings
from etf_bot.constants import IST
from etf_bot.db import Database
from etf_bot.ranking import ETFSnapshot, RankedETF


def ranked(*rows: tuple[str, float, float]) -> list[RankedETF]:
    """Build an already-ranked list from (symbol, ltp, fall_pct) tuples."""
    out = []
    for i, (sym, ltp, fall) in enumerate(rows, start=1):
        high = ltp / (1 - fall / 100) if fall < 100 else ltp
        out.append(RankedETF(rank=i, symbol=sym, ltp=ltp, high_52w=high, fall_pct=fall))
    return out


class FakeMarketData:
    def __init__(self, snapshots: list[ETFSnapshot] | None = None, error: Exception | None = None):
        self.snapshots = snapshots or []
        self.error = error
        self.calls = 0

    def set_ltp(self, symbol: str, ltp: float) -> None:
        self.snapshots = [ETFSnapshot(s.symbol, ltp if s.symbol == symbol else s.ltp,
                                      s.high_52w, s.ltp_source) for s in self.snapshots]

    def get_snapshots(self, symbols):
        self.calls += 1
        if self.error:
            raise self.error
        return [s for s in self.snapshots if s.symbol in symbols], []


class FakeNotifier:
    def __init__(self):
        self.messages: list[str] = []

    def send(self, text: str) -> bool:
        self.messages.append(text)
        return True


@pytest.fixture
def cfg() -> Settings:
    return Settings(dry_run=True, total_capital=100_000, order_fill_timeout_sec=0)


@pytest.fixture
def db():
    d = Database(":memory:", paper=True)
    yield d
    d.close()


@pytest.fixture
def market_time():
    return datetime(2026, 11, 30, 14, 45, tzinfo=IST)  # a Monday


@pytest.fixture
def snapshots() -> list[ETFSnapshot]:
    # fall % from high: PHARMABEES 20, ITBEES 15, METALIETF 10, others smaller
    return [
        ETFSnapshot("NIFTYBEES", 270.0, 280.0, "test"),
        ETFSnapshot("PHARMABEES", 20.0, 25.0, "test"),
        ETFSnapshot("ITBEES", 34.0, 40.0, "test"),
        ETFSnapshot("METALIETF", 9.0, 10.0, "test"),
        ETFSnapshot("GOLDBEES", 100.0, 101.0, "test"),
    ]
