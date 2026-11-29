"""Small pure helpers: tick rounding, price maths, formatting, retry, clock."""
from __future__ import annotations

import functools
import logging
import math
import time
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, TypeVar

from .constants import IST, ORDER_TAG_PREFIX

log = logging.getLogger(__name__)

T = TypeVar("T")

_ROUNDING = {"nearest": ROUND_HALF_UP, "up": ROUND_CEILING, "down": ROUND_FLOOR}
_NOISE = Decimal("0.000001")


def round_to_tick(price: float, tick: float = 0.05, mode: str = "nearest") -> float:
    """Round ``price`` to a multiple of ``tick``.

    ``mode`` is ``nearest`` (half-up), ``up`` (ceiling) or ``down`` (floor). The price is first
    quantised to 1e-6 so binary float noise (e.g. ``22.650000000000002``) never bumps a value
    that is already on-tick up to the next tick.
    """
    if mode not in _ROUNDING:
        raise ValueError(f"unknown rounding mode {mode!r}")
    if tick is None or tick <= 0:
        raise ValueError("tick must be > 0")
    if price is None or not math.isfinite(price) or price <= 0:
        raise ValueError(f"invalid price {price!r}")
    p = Decimal(repr(float(price))).quantize(_NOISE, rounding=ROUND_HALF_UP)
    t = Decimal(repr(float(tick)))
    units = (p / t).quantize(Decimal(1), rounding=_ROUNDING[mode])
    if units < 1:
        units = Decimal(1)
    return float(units * t)


def buy_limit_price(ltp: float, buffer_pct: float, tick: float) -> float:
    """Marketable-limit buy price: LTP × (1 + buffer), rounded *up* to the tick."""
    return round_to_tick(ltp * (1 + buffer_pct / 100.0), tick, "up")


def target_price(buy_price: float, target_pct: float, tick: float) -> float:
    """Exit price: buy × (1 + target), rounded *up* so the gain is never below target."""
    return round_to_tick(buy_price * (1 + target_pct / 100.0), tick, "up")


def pct_fall(high: float, ltp: float) -> float:
    """Percentage fall of ``ltp`` from ``high`` (0 when at/above high)."""
    if high <= 0:
        raise ValueError("high must be > 0")
    return max(0.0, (high - ltp) / high * 100.0)


def fmt_inr(amount: float, decimals: int = 2, sign: bool = False) -> str:
    """Format a number in Indian digit grouping, e.g. 100000 → '₹1,00,000.00'."""
    neg = amount < 0
    s = f"{abs(amount):.{decimals}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups: list[str] = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    prefix = "-" if neg else ("+" if sign and amount > 0 else "")
    return f"{prefix}₹{whole}" + (f".{frac}" if frac else "")


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist() -> date:
    return now_ist().date()


def order_tag(d: date) -> str:
    return f"{ORDER_TAG_PREFIX}{d:%Y%m%d}"


def retry(
    times: int = 3,
    delay: float = 2.0,
    backoff: float = 2.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Retry decorator with exponential backoff. Use ONLY for idempotent reads."""

    def deco(fn: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            wait = delay
            for attempt in range(1, times + 1):
                try:
                    return fn(*args, **kwargs)
                except exceptions as exc:  # type: ignore[misc]
                    if attempt == times:
                        raise
                    log.warning("%s failed (attempt %d/%d): %s; retrying in %.1fs",
                                fn.__name__, attempt, times, exc, wait)
                    sleep(wait)
                    wait *= backoff
            raise AssertionError("unreachable")

        return wrapper

    return deco
