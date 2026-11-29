"""Static constants shared across the bot."""
from __future__ import annotations

from datetime import time, timedelta, timezone

# IST has no DST, so a fixed offset avoids a tzdata dependency (important on Windows).
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

EXCHANGE = "NSE"
YF_SUFFIX = ".NS"

DEFAULT_WATCHLIST: tuple[str, ...] = (
    "NIFTYBEES",
    "JUNIORBEES",
    "MID150BEES",
    "BANKBEES",
    "CPSEETF",
    "ITBEES",
    "PHARMABEES",
    "AUTOBEES",
    "METALIETF",
    "GOLDBEES",
)

MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)
LAST_ORDER_TIME = time(15, 25)  # do not send fresh buys after this

# A GTT trigger too close to LTP is rejected by Kite; below this gap we place a direct sell.
GTT_MIN_TRIGGER_GAP = 0.0025

ORDER_TAG_PREFIX = "ETFSHOP"  # + yyyymmdd → 15 chars (Kite tag limit is 20)
EXIT_ORDER_TAG = "ETFSHOPEXIT"

# Lot states
LOT_PENDING_BUY = "PENDING_BUY"
LOT_OPEN = "OPEN"
LOT_CLOSED = "CLOSED"
LOT_CANCELLED = "CANCELLED"
ACTIVE_LOT_STATES = (LOT_PENDING_BUY, LOT_OPEN)

# Daily-run states
RUN_STARTED = "STARTED"
RUN_NO_BUY = "NO_BUY"
RUN_ORDER_PENDING = "ORDER_PENDING"
RUN_ORDER_PLACED = "ORDER_PLACED"
RUN_FAILED = "FAILED"
BUY_ALLOWED_RUN_STATES = (RUN_STARTED, RUN_FAILED)

MODE_LIVE = "LIVE"
MODE_PAPER = "PAPER"
