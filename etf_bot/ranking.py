"""Rank ETFs by percentage fall from their 52-week high (pure, no I/O)."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from .utils import pct_fall


@dataclass(frozen=True)
class ETFSnapshot:
    symbol: str
    ltp: float
    high_52w: float
    ltp_source: str = "unknown"


@dataclass(frozen=True)
class RankedETF:
    rank: int
    symbol: str
    ltp: float
    high_52w: float
    fall_pct: float


def _valid(x: float | None) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def rank_etfs(snapshots: Iterable[ETFSnapshot]) -> list[RankedETF]:
    """Deepest fall first; ties broken alphabetically so results are deterministic."""
    rows: list[tuple[float, str, float, float]] = []
    for s in snapshots:
        if not (_valid(s.ltp) and _valid(s.high_52w)):
            continue
        high = max(s.high_52w, s.ltp)  # a fresh high today means 0% fall
        rows.append((pct_fall(high, s.ltp), s.symbol, s.ltp, high))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [RankedETF(rank=i, symbol=sym, ltp=ltp, high_52w=high, fall_pct=round(fall, 4))
            for i, (fall, sym, ltp, high) in enumerate(rows, start=1)]
