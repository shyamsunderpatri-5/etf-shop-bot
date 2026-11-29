"""ETF Shop buy-decision engine (pure, no I/O).

Rules
-----
1. Priority 1: the highest-ranked ETF within the top ``top_n`` (default 3) that has 0 held slots.
2. Priority 2 (averaging): reached only when every top-``top_n`` ETF is already held. Pick the
   highest-ranked of them that has fewer than ``max_slots_per_etf`` slots *and* whose LTP is
   at least ``averaging_gap_pct`` below its most recent (LIFO) buy price.
3. quantity = floor(slot_amount / LTP); CNC LIMIT at LTP × (1 + buffer) rounded up to tick.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from typing import Mapping, Sequence

from .ranking import RankedETF
from .utils import buy_limit_price

BUY = "BUY"
NONE = "NONE"
_EPS = 1e-9


@dataclass(frozen=True)
class StrategyParams:
    total_slots: int = 40
    max_slots_per_etf: int = 6
    averaging_gap_pct: float = 3.0
    top_n_candidates: int = 3
    buy_limit_buffer_pct: float = 0.1
    tick_size: float = 0.05

    @classmethod
    def from_settings(cls, cfg) -> "StrategyParams":
        return cls(
            total_slots=cfg.total_slots,
            max_slots_per_etf=cfg.max_slots_per_etf,
            averaging_gap_pct=cfg.averaging_gap_pct,
            top_n_candidates=cfg.top_n_candidates,
            buy_limit_buffer_pct=cfg.buy_limit_buffer_pct,
            tick_size=cfg.tick_size,
        )


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    symbol: str | None = None
    priority: int | None = None
    rank: int | None = None
    ltp: float | None = None
    quantity: int = 0
    limit_price: float | None = None
    slot_amount: float = 0.0
    reference_price: float | None = None  # LIFO buy price used for averaging

    @property
    def is_buy(self) -> bool:
        return self.action == BUY

    @property
    def order_value(self) -> float:
        return self.quantity * (self.limit_price or 0.0)

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def _none(reason: str, slot_amount: float) -> Decision:
    return Decision(action=NONE, reason=reason, slot_amount=slot_amount)


def averaging_threshold(last_buy_price: float, gap_pct: float) -> float:
    """Highest LTP at which averaging is allowed."""
    return last_buy_price * (1 - gap_pct / 100.0)


def decide(
    ranked: Sequence[RankedETF],
    held: Mapping[str, Sequence[float]],
    slots_used: int,
    slot_amount: float,
    params: StrategyParams,
    available_cash: float | None = None,
) -> Decision:
    """Return today's single buy decision.

    ``held`` maps symbol → buy prices of its active lots in chronological order, so the last
    element is the most recent (LIFO) buy.
    """
    if not ranked:
        return _none("No ranked ETFs (market data unavailable)", slot_amount)
    if slots_used >= params.total_slots:
        return _none(f"All {params.total_slots} slots in use", slot_amount)
    if slot_amount <= 0:
        return _none("Slot amount is zero", slot_amount)

    top = list(ranked[: params.top_n_candidates])
    pick: RankedETF | None = None
    priority = None
    reason = ""
    ref_price = None

    # Priority 1: fresh ETF inside the top-N.
    for r in top:
        if len(held.get(r.symbol, ())) == 0:
            pick, priority = r, 1
            reason = f"P1: #{r.rank} {r.symbol} not held, {r.fall_pct:.2f}% below 52W high"
            break

    # Priority 2: averaging, only when all of the top-N are held.
    skipped: list[str] = []
    if pick is None:
        for r in top:
            lots = held.get(r.symbol, ())
            if len(lots) >= params.max_slots_per_etf:
                skipped.append(f"{r.symbol} at {params.max_slots_per_etf}-slot cap")
                continue
            last = float(lots[-1])
            threshold = averaging_threshold(last, params.averaging_gap_pct)
            if r.ltp <= threshold + _EPS:
                gap = (last - r.ltp) / last * 100
                pick, priority, ref_price = r, 2, last
                reason = (f"P2 averaging: #{r.rank} {r.symbol} LTP {r.ltp:.2f} is {gap:.2f}% "
                          f"below last buy {last:.2f} ({len(lots)} slots held)")
                break
            gap = (last - r.ltp) / last * 100
            skipped.append(f"{r.symbol} only {gap:.2f}% below last buy {last:.2f} "
                           f"(need ≥{params.averaging_gap_pct:g}%)")

    if pick is None:
        return _none("No buy today: top " f"{len(top)} all held; " + "; ".join(skipped),
                     slot_amount)

    qty = math.floor(slot_amount / pick.ltp)
    if qty < 1:
        return _none(f"{pick.symbol} LTP {pick.ltp:.2f} exceeds slot amount {slot_amount:.2f}",
                     slot_amount)
    limit = buy_limit_price(pick.ltp, params.buy_limit_buffer_pct, params.tick_size)
    value = qty * limit
    if available_cash is not None and value > available_cash + _EPS:
        return _none(f"Slot cash exhausted: need {value:.2f} for {pick.symbol}, "
                     f"free capital {available_cash:.2f}", slot_amount)

    return Decision(action=BUY, reason=reason, symbol=pick.symbol, priority=priority,
                    rank=pick.rank, ltp=pick.ltp, quantity=qty, limit_price=limit,
                    slot_amount=slot_amount, reference_price=ref_price)
