"""NSE trading calendar: weekends, exchange holidays and market-hours checks.

The built-in list covers NSE equity-segment trading holidays for 2025 and 2026. NSE publishes
the next year's list each December. Add it here, or point ``NSE_HOLIDAYS_FILE`` at a file with
one ``YYYY-MM-DD`` per line (``#`` comments allowed).
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path

from .constants import IST, LAST_ORDER_TIME, MARKET_CLOSE, MARKET_OPEN

log = logging.getLogger(__name__)

_NSE_HOLIDAYS: dict[int, list[str]] = {
    2025: [
        "2025-02-26",  # Mahashivratri
        "2025-03-14",  # Holi
        "2025-03-31",  # Id-Ul-Fitr
        "2025-04-10",  # Shri Mahavir Jayanti
        "2025-04-14",  # Dr. Baba Saheb Ambedkar Jayanti
        "2025-04-18",  # Good Friday
        "2025-05-01",  # Maharashtra Day
        "2025-08-15",  # Independence Day
        "2025-08-27",  # Ganesh Chaturthi
        "2025-10-02",  # Gandhi Jayanti / Dussehra
        "2025-10-21",  # Diwali Laxmi Pujan (muhurat session only)
        "2025-10-22",  # Diwali Balipratipada
        "2025-11-05",  # Guru Nanak Jayanti
        "2025-12-25",  # Christmas
    ],
    2026: [
        "2026-01-26",  # Republic Day
        "2026-03-03",  # Holi
        "2026-03-26",  # Shri Ram Navami
        "2026-03-31",  # Shri Mahavir Jayanti
        "2026-04-03",  # Good Friday
        "2026-04-14",  # Dr. Baba Saheb Ambedkar Jayanti
        "2026-05-01",  # Maharashtra Day
        "2026-05-28",  # Bakri Id
        "2026-06-26",  # Muharram
        "2026-09-14",  # Ganesh Chaturthi
        "2026-10-02",  # Mahatma Gandhi Jayanti
        "2026-10-20",  # Dussehra
        "2026-11-10",  # Diwali Balipratipada
        "2026-11-24",  # Prakash Gurpurb Sri Guru Nanak Dev
        "2026-12-25",  # Christmas
    ],
}


def load_holidays(extra_file: Path | None = None) -> set[date]:
    days = {date.fromisoformat(d) for year in _NSE_HOLIDAYS.values() for d in year}
    if extra_file:
        path = Path(extra_file)
        if not path.exists():
            log.warning("NSE_HOLIDAYS_FILE %s not found; using built-in list only", path)
        else:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    days.add(date.fromisoformat(line))
    return days


def is_trading_day(d: date, holidays: set[date] | None = None) -> tuple[bool, str]:
    """Return ``(is_trading_day, reason)``."""
    holidays = load_holidays() if holidays is None else holidays
    if d.weekday() >= 5:
        return False, f"{d:%a %d %b %Y} is a weekend"
    if d in holidays:
        return False, f"{d:%a %d %b %Y} is an NSE trading holiday"
    if not any(h.year == d.year for h in holidays):
        log.warning("No NSE holiday list loaded for %d; only weekends are skipped. "
                    "Update market_calendar.py or NSE_HOLIDAYS_FILE.", d.year)
    return True, "trading day"


def _ist_time(now: datetime):
    return (now.astimezone(IST) if now.tzinfo else now).time()


def is_market_hours(now: datetime) -> bool:
    return MARKET_OPEN <= _ist_time(now) <= MARKET_CLOSE


def is_order_window(now: datetime) -> bool:
    """True when a fresh buy may be sent (09:15 – 15:25 IST)."""
    return MARKET_OPEN <= _ist_time(now) <= LAST_ORDER_TIME
