"""SQLite persistence: lots (LIFO slot tracking), daily-run idempotency lock, kv, paper orders."""
from __future__ import annotations

import json
import sqlite3
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from .constants import (
    ACTIVE_LOT_STATES,
    BUY_ALLOWED_RUN_STATES,
    LOT_CLOSED,
    MODE_LIVE,
    MODE_PAPER,
    RUN_ORDER_PENDING,
    RUN_STARTED,
)
from .utils import now_ist

SCHEMA = """
CREATE TABLE IF NOT EXISTS lots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol        TEXT    NOT NULL,
    status        TEXT    NOT NULL
                  CHECK (status IN ('PENDING_BUY','OPEN','CLOSED','CANCELLED')),
    quantity      INTEGER NOT NULL CHECK (quantity >= 0),
    buy_price     REAL    NOT NULL,
    buy_order_id  TEXT,
    buy_date      TEXT    NOT NULL,
    target_price  REAL,
    gtt_id        TEXT,
    sell_order_id TEXT,
    sell_price    REAL,
    sell_date     TEXT,
    realized_pnl  REAL,
    charges       REAL    NOT NULL DEFAULT 0.0,
    is_paper      INTEGER NOT NULL DEFAULT 0,
    notes         TEXT,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lots_mode_status ON lots(is_paper, status, symbol);
CREATE INDEX IF NOT EXISTS idx_lots_buy_order ON lots(buy_order_id);

CREATE TABLE IF NOT EXISTS daily_runs (
    run_date   TEXT NOT NULL,
    mode       TEXT NOT NULL,
    status     TEXT NOT NULL,
    decision   TEXT,
    order_id   TEXT,
    lot_id     INTEGER,
    message    TEXT,
    attempts   INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_date, mode)
);

CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    snap_date      TEXT NOT NULL,
    mode           TEXT NOT NULL,
    total_capital  REAL NOT NULL,
    invested       REAL NOT NULL,
    market_value   REAL NOT NULL,
    cash           REAL NOT NULL,
    realized_pnl   REAL NOT NULL,
    unrealized_pnl REAL NOT NULL,
    total_equity   REAL NOT NULL,
    slots_used     INTEGER NOT NULL,
    total_slots    INTEGER NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (snap_date, mode)
);

CREATE TABLE IF NOT EXISTS latest_quotes (
    symbol     TEXT NOT NULL,
    mode       TEXT NOT NULL,
    ltp        REAL NOT NULL,
    high_52w   REAL NOT NULL,
    fall_pct   REAL NOT NULL,
    rank       INTEGER,
    ltp_source TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (symbol, mode)
);

CREATE TABLE IF NOT EXISTS kv (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    kind          TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    quantity      INTEGER NOT NULL,
    price         REAL NOT NULL,
    trigger_price REAL,
    status        TEXT NOT NULL,
    tag           TEXT,
    created_date  TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
"""

_LOT_UPDATABLE = {
    "status", "quantity", "buy_price", "buy_order_id", "target_price", "gtt_id",
    "sell_order_id", "sell_price", "sell_date", "realized_pnl", "charges", "notes",
}
_RUN_UPDATABLE = {"status", "decision", "order_id", "lot_id", "message"}


BUSY_TIMEOUT_MS = 30_000


class _Result:
    """Fully materialized query result with the cursor attributes callers use."""

    __slots__ = ("_rows", "rowcount", "lastrowid")

    def __init__(self, rows: list[sqlite3.Row], rowcount: int, lastrowid: int | None):
        self._rows = rows
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self) -> sqlite3.Row | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[sqlite3.Row]:
        return list(self._rows)


@dataclass
class Lot:
    id: int
    symbol: str
    status: str
    quantity: int
    buy_price: float
    buy_order_id: str | None
    buy_date: date
    target_price: float | None
    gtt_id: str | None
    sell_order_id: str | None
    sell_price: float | None
    sell_date: date | None
    realized_pnl: float | None
    is_paper: bool
    notes: str | None
    charges: float = 0.0

    @property
    def cost(self) -> float:
        return self.quantity * self.buy_price

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Lot":
        keys = r.keys()
        return cls(
            id=r["id"], symbol=r["symbol"], status=r["status"], quantity=r["quantity"],
            buy_price=r["buy_price"], buy_order_id=r["buy_order_id"],
            buy_date=date.fromisoformat(r["buy_date"]), target_price=r["target_price"],
            gtt_id=r["gtt_id"], sell_order_id=r["sell_order_id"], sell_price=r["sell_price"],
            sell_date=date.fromisoformat(r["sell_date"]) if r["sell_date"] else None,
            realized_pnl=r["realized_pnl"], is_paper=bool(r["is_paper"]), notes=r["notes"],
            charges=float(r["charges"] or 0.0) if "charges" in keys else 0.0,
        )


@dataclass
class PaperOrder:
    id: str
    kind: str
    symbol: str
    quantity: int
    price: float
    trigger_price: float | None
    status: str
    tag: str | None
    created_date: date


def _ts() -> str:
    return now_ist().isoformat(timespec="seconds")


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


class Database:
    """Thin repository over SQLite. All lot/run queries are scoped to paper *or* live mode."""

    def __init__(self, path: str | Path, paper: bool):
        self.path = str(path)
        self.paper = paper
        self.mode = MODE_PAPER if paper else MODE_LIVE
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        # 30s busy wait (also set via connect(timeout=30)) so readers such as the web
        # dashboard never fail with "database is locked" while cron writes.
        self.conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        if self.path != ":memory:":
            # WAL: readers never block the writer and vice versa (persistent per file).
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Idempotent, additive-only schema upgrades (never drops or rewrites data)."""
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(lots)").fetchall()}
        if "charges" not in cols:
            try:
                self.conn.execute("ALTER TABLE lots ADD COLUMN charges REAL NOT NULL DEFAULT 0.0")
            except sqlite3.OperationalError as exc:
                # Another process (cron vs web) migrated between our check and ALTER.
                if "duplicate column" not in str(exc).lower():
                    raise

    def close(self) -> None:
        self.conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> "_Result":
        # Rows are fetched while holding the lock: the connection is shared across threads
        # (web threadpool), so a lazily-iterated cursor would race with other statements.
        with self._lock, self.conn:
            cur = self.conn.execute(sql, tuple(params))
            return _Result(cur.fetchall(), cur.rowcount, cur.lastrowid)

    # ---- kv ----------------------------------------------------------------------------
    def kv_get(self, key: str) -> Any:
        row = self._exec("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def kv_set(self, key: str, value: Any) -> None:
        self._exec(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), _ts()),
        )

    # ---- daily runs (idempotency) -------------------------------------------------------
    def begin_run(self, d: date) -> dict:
        ts = _ts()
        cur = self._exec(
            "INSERT OR IGNORE INTO daily_runs(run_date,mode,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?)", (d.isoformat(), self.mode, RUN_STARTED, ts, ts))
        if cur.rowcount == 0:
            self._exec("UPDATE daily_runs SET attempts=attempts+1, updated_at=? "
                       "WHERE run_date=? AND mode=?", (ts, d.isoformat(), self.mode))
        return self.get_run(d)  # type: ignore[return-value]

    def get_run(self, d: date) -> dict | None:
        row = self._exec("SELECT * FROM daily_runs WHERE run_date=? AND mode=?",
                         (d.isoformat(), self.mode)).fetchone()
        return dict(row) if row else None

    def recent_runs(self, limit: int = 10) -> list[dict]:
        rows = self._exec("SELECT * FROM daily_runs WHERE mode=? ORDER BY run_date DESC LIMIT ?",
                          (self.mode, limit)).fetchall()
        return [dict(r) for r in rows]

    def buy_allowed(self, d: date) -> bool:
        row = self.get_run(d)
        return row is None or row["status"] in BUY_ALLOWED_RUN_STATES

    def claim_buy(self, d: date, decision_json: str) -> bool:
        """Atomic compare-and-set STARTED/FAILED → ORDER_PENDING. True if this caller won."""
        placeholders = ",".join("?" * len(BUY_ALLOWED_RUN_STATES))
        cur = self._exec(
            f"UPDATE daily_runs SET status=?, decision=?, updated_at=? "
            f"WHERE run_date=? AND mode=? AND status IN ({placeholders})",
            (RUN_ORDER_PENDING, decision_json, _ts(), d.isoformat(), self.mode,
             *BUY_ALLOWED_RUN_STATES),
        )
        return cur.rowcount == 1

    def update_run(self, d: date, **fields: Any) -> None:
        bad = set(fields) - _RUN_UPDATABLE
        if bad:
            raise ValueError(f"cannot update run fields {bad}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE daily_runs SET {sets}, updated_at=? WHERE run_date=? AND mode=?",
                   (*fields.values(), _ts(), d.isoformat(), self.mode))

    # ---- lots ----------------------------------------------------------------------------
    def create_lot(self, *, symbol: str, quantity: int, buy_price: float, buy_date: date,
                   status: str, buy_order_id: str | None = None,
                   target_price: float | None = None, charges: float = 0.0,
                   notes: str | None = None) -> int:
        ts = _ts()
        cur = self._exec(
            "INSERT INTO lots(symbol,status,quantity,buy_price,buy_order_id,buy_date,"
            "target_price,charges,is_paper,notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (symbol, status, int(quantity), float(buy_price), buy_order_id, buy_date.isoformat(),
             target_price, float(charges), int(self.paper), notes, ts, ts),
        )
        return int(cur.lastrowid)

    def update_lot(self, lot_id: int, **fields: Any) -> None:
        bad = set(fields) - _LOT_UPDATABLE
        if bad:
            raise ValueError(f"cannot update lot fields {bad}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE lots SET {sets}, updated_at=? WHERE id=? AND is_paper=?",
                   (*(_iso(v) for v in fields.values()), _ts(), lot_id, int(self.paper)))

    def get_lot(self, lot_id: int) -> Lot | None:
        row = self._exec("SELECT * FROM lots WHERE id=? AND is_paper=?",
                         (lot_id, int(self.paper))).fetchone()
        return Lot.from_row(row) if row else None

    def lot_by_buy_order(self, order_id: str) -> Lot | None:
        row = self._exec("SELECT * FROM lots WHERE buy_order_id=? AND is_paper=?",
                         (order_id, int(self.paper))).fetchone()
        return Lot.from_row(row) if row else None

    def lots(self, statuses: Iterable[str] | None = None) -> list[Lot]:
        sql = "SELECT * FROM lots WHERE is_paper=?"
        params: list[Any] = [int(self.paper)]
        if statuses is not None:
            st = list(statuses)
            sql += f" AND status IN ({','.join('?' * len(st))})"
            params += st
        sql += " ORDER BY buy_date ASC, id ASC"
        return [Lot.from_row(r) for r in self._exec(sql, params).fetchall()]

    def active_lots_by_symbol(self) -> dict[str, list[Lot]]:
        """Active (PENDING_BUY/OPEN) lots grouped per symbol, oldest → newest (LIFO = [-1])."""
        out: dict[str, list[Lot]] = defaultdict(list)
        for lot in self.lots(ACTIVE_LOT_STATES):
            out[lot.symbol].append(lot)
        return dict(out)

    def active_slot_count(self) -> int:
        return len(self.lots(ACTIVE_LOT_STATES))

    def realized_pnl(self) -> float:
        row = self._exec("SELECT COALESCE(SUM(realized_pnl),0) AS p FROM lots "
                         "WHERE is_paper=? AND status=?", (int(self.paper), LOT_CLOSED)).fetchone()
        return float(row["p"])

    def total_charges(self, statuses: Iterable[str] | None = None) -> float:
        sql = "SELECT COALESCE(SUM(charges),0) AS c FROM lots WHERE is_paper=?"
        params: list[Any] = [int(self.paper)]
        if statuses is not None:
            st = list(statuses)
            sql += f" AND status IN ({','.join('?' * len(st))})"
            params += st
        row = self._exec(sql, params).fetchone()
        return float(row["c"])

    # ---- latest quotes & portfolio snapshots ---------------------------------------------
    def save_latest_quotes(self, quotes: Iterable[Mapping[str, Any]]) -> None:
        ts = _ts()
        rows = [
            (
                str(q["symbol"]),
                self.mode,
                float(q["ltp"]),
                float(q["high_52w"]),
                float(q["fall_pct"]),
                int(q["rank"]) if q.get("rank") is not None else None,
                q.get("ltp_source"),
                ts,
            )
            for q in quotes
        ]
        if not rows:
            return
        with self._lock, self.conn:
            self.conn.executemany(
                "INSERT INTO latest_quotes"
                "(symbol,mode,ltp,high_52w,fall_pct,rank,ltp_source,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol,mode) DO UPDATE SET "
                "ltp=excluded.ltp, high_52w=excluded.high_52w, fall_pct=excluded.fall_pct, "
                "rank=excluded.rank, ltp_source=excluded.ltp_source, updated_at=excluded.updated_at",
                rows,
            )

    def latest_quotes(self) -> list[dict]:
        rows = self._exec(
            "SELECT * FROM latest_quotes WHERE mode=? "
            "ORDER BY COALESCE(rank, 9999) ASC, symbol ASC",
            (self.mode,),
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_ltps(self) -> dict[str, float]:
        rows = self._exec(
            "SELECT symbol, ltp FROM latest_quotes WHERE mode=?",
            (self.mode,),
        ).fetchall()
        return {r["symbol"]: float(r["ltp"]) for r in rows}

    def save_portfolio_snapshot(
        self,
        snap_date: date,
        *,
        total_capital: float,
        invested: float,
        market_value: float,
        cash: float,
        realized_pnl: float,
        unrealized_pnl: float,
        total_equity: float,
        slots_used: int,
        total_slots: int,
    ) -> None:
        ts = _ts()
        self._exec(
            "INSERT INTO portfolio_snapshots"
            "(snap_date,mode,total_capital,invested,market_value,cash,"
            "realized_pnl,unrealized_pnl,total_equity,slots_used,total_slots,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(snap_date,mode) DO UPDATE SET "
            "total_capital=excluded.total_capital, invested=excluded.invested, "
            "market_value=excluded.market_value, cash=excluded.cash, "
            "realized_pnl=excluded.realized_pnl, unrealized_pnl=excluded.unrealized_pnl, "
            "total_equity=excluded.total_equity, slots_used=excluded.slots_used, "
            "total_slots=excluded.total_slots, updated_at=excluded.updated_at",
            (
                snap_date.isoformat(),
                self.mode,
                float(total_capital),
                float(invested),
                float(market_value),
                float(cash),
                float(realized_pnl),
                float(unrealized_pnl),
                float(total_equity),
                int(slots_used),
                int(total_slots),
                ts,
            ),
        )

    def portfolio_snapshots(self, limit: int = 365) -> list[dict]:
        rows = self._exec(
            "SELECT * FROM ("
            "SELECT * FROM portfolio_snapshots WHERE mode=? ORDER BY snap_date DESC LIMIT ?"
            ") ORDER BY snap_date ASC",
            (self.mode, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- paper exchange ------------------------------------------------------------------
    def paper_insert(self, *, kind: str, symbol: str, quantity: int, price: float, status: str,
                     created_date: date, trigger_price: float | None = None,
                     tag: str | None = None) -> str:
        ts = _ts()
        cur = self._exec(
            "INSERT INTO paper_orders(kind,symbol,quantity,price,trigger_price,status,tag,"
            "created_date,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (kind, symbol, int(quantity), float(price), trigger_price, status, tag,
             created_date.isoformat(), ts, ts),
        )
        return f"PAPER-{cur.lastrowid}"

    @staticmethod
    def _paper_pk(paper_id: str) -> int | None:
        try:
            return int(str(paper_id).removeprefix("PAPER-"))
        except ValueError:
            return None

    def paper_get(self, paper_id: str) -> PaperOrder | None:
        pk = self._paper_pk(paper_id)
        if pk is None:
            return None
        row = self._exec("SELECT * FROM paper_orders WHERE id=?", (pk,)).fetchone()
        return self._paper_from_row(row) if row else None

    def paper_set_status(self, paper_id: str, status: str) -> None:
        pk = self._paper_pk(paper_id)
        self._exec("UPDATE paper_orders SET status=?, updated_at=? WHERE id=?", (status, _ts(), pk))

    def paper_by_tag(self, tag: str, kind: str = "BUY") -> list[PaperOrder]:
        rows = self._exec("SELECT * FROM paper_orders WHERE tag=? AND kind=? ORDER BY id",
                          (tag, kind)).fetchall()
        return [self._paper_from_row(r) for r in rows]

    @staticmethod
    def _paper_from_row(r: sqlite3.Row) -> PaperOrder:
        return PaperOrder(
            id=f"PAPER-{r['id']}", kind=r["kind"], symbol=r["symbol"], quantity=r["quantity"],
            price=r["price"], trigger_price=r["trigger_price"], status=r["status"], tag=r["tag"],
            created_date=date.fromisoformat(r["created_date"]),
        )
