"""Read-only database queries and view-model builders for the web dashboard."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from ..config import Settings
from ..constants import (
    ACTIVE_LOT_STATES,
    LOT_CLOSED,
    LOT_OPEN,
    LOT_PENDING_BUY,
    MODE_LIVE,
    MODE_PAPER,
)
from ..db import Database, Lot
from ..utils import fmt_inr


_URL_CREDS = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@")
_TOKEN_KV = re.compile(r"(?i)\b(access_token|request_token|api_secret|password|totp|enctoken)"
                       r"(['\"]?\s*[:=]\s*['\"]?)[^\s'\",&}]+")


def redact(text: str | None, cfg: Settings | None = None) -> str:
    """Strip secrets from free text (run messages, notes) before it reaches HTML/CSV."""
    if not text:
        return ""
    out = _URL_CREDS.sub(r"\1***@", str(text))
    out = _TOKEN_KV.sub(r"\1\2***", out)
    if cfg is not None:
        for secret in (cfg.kite_api_secret, cfg.kite_password, cfg.kite_totp_secret,
                       cfg.telegram_bot_token, cfg.ui_password, cfg.ui_session_secret,
                       cfg.https_proxy):
            if secret and len(secret) >= 4:
                out = out.replace(secret, "***")
    return out


def normalize_mode(mode: str | None, default_mode: str) -> str:
    if mode:
        m = mode.strip().upper()
        if m in (MODE_PAPER, MODE_LIVE):
            return m
    return default_mode if default_mode in (MODE_PAPER, MODE_LIVE) else MODE_PAPER


class DbResolver:
    """Provides read-only access to the PAPER and LIVE SQLite databases."""

    def __init__(
        self,
        cfg: Settings,
        paper_db: Database | None = None,
        live_db: Database | None = None,
    ):
        self.cfg = cfg
        self._injected = {MODE_PAPER: paper_db, MODE_LIVE: live_db}
        self._cached: dict[str, Database] = {}
        self._lock = threading.Lock()

    def db_path(self, mode: str) -> Path:
        return self.cfg.db_path_for(paper=(mode == MODE_PAPER))

    def get(self, mode: str) -> Database | None:
        injected = self._injected.get(mode)
        if injected is not None:
            return injected
        path = self.db_path(mode)
        if not path.exists():
            return None
        with self._lock:
            if mode not in self._cached:
                self._cached[mode] = Database(path, paper=(mode == MODE_PAPER))
            return self._cached[mode]

    def close(self) -> None:
        with self._lock:
            for db in self._cached.values():
                db.close()
            self._cached.clear()


def _decision_summary(raw: str | None) -> str:
    if not raw:
        return "—"
    try:
        d = json.loads(raw)
    except (TypeError, ValueError):
        return raw[:80]
    if not isinstance(d, dict):
        return raw[:80]
    action = d.get("action")
    if action == "BUY":
        sym = d.get("symbol", "?")
        qty = d.get("quantity", 0)
        price = d.get("limit_price")
        prio = d.get("priority", "")
        p_txt = f" (P{prio})" if prio else ""
        try:
            px_txt = f" @ {fmt_inr(float(price))}" if price is not None else ""
        except (TypeError, ValueError):
            px_txt = ""
        return f"BUY {qty} × {sym}{px_txt}{p_txt}"
    if action == "NONE":
        return f"NONE: {d.get('reason', '')}"
    return raw[:80]


def get_overview(db: Database | None, cfg: Settings, mode: str, db_path: Path) -> dict[str, Any]:
    active_lots = db.lots(ACTIVE_LOT_STATES) if db else []
    open_lots = [l for l in active_lots if l.status == LOT_OPEN]
    pending_lots = [l for l in active_lots if l.status == LOT_PENDING_BUY]
    closed_lots = db.lots([LOT_CLOSED]) if db else []
    ltps = db.latest_ltps() if db else {}
    quotes = db.latest_quotes() if db else []
    snapshots = db.portfolio_snapshots(limit=365) if db else []

    realized_pnl = round(db.realized_pnl(), 2) if db else 0.0  # gross, closed lots only
    # Net realized only deducts charges of CLOSED lots; cash/equity deduct every charge paid.
    closed_charges = round(db.total_charges([LOT_CLOSED]), 2) if db else 0.0
    total_charges = round(db.total_charges(), 2) if db else 0.0
    invested = round(sum(l.cost for l in active_lots), 2)

    unrealized_pnl = 0.0
    market_value = 0.0
    priced_cost = 0.0  # cost basis of lots that actually have a quote
    missing_ltp_count = 0
    for lot in open_lots:
        ltp = ltps.get(lot.symbol)
        if ltp is not None and ltp > 0:
            market_value += lot.quantity * ltp
            unrealized_pnl += (ltp - lot.buy_price) * lot.quantity
            priced_cost += lot.cost
        else:
            market_value += lot.cost
            missing_ltp_count += 1
    for lot in pending_lots:
        market_value += lot.cost

    market_value = round(market_value, 2)
    unrealized_pnl = round(unrealized_pnl, 2)
    unrealized_pct = round((unrealized_pnl / priced_cost) * 100, 2) if priced_cost > 0 else 0.0

    # Mirrors DailyRunner._effective_capital (strategy compounds on gross realized P&L).
    effective_capital = cfg.total_capital + (realized_pnl if cfg.compound_profits else 0.0)
    slot_amount = round(effective_capital / max(cfg.total_slots, 1), 2)
    cash = round(cfg.total_capital + realized_pnl - total_charges - invested, 2)
    total_equity = round(cfg.total_capital + realized_pnl - total_charges + unrealized_pnl, 2)
    total_return_pct = (
        round(((total_equity - cfg.total_capital) / cfg.total_capital) * 100, 2)
        if cfg.total_capital > 0
        else 0.0
    )

    wins = sum(1 for l in closed_lots if (l.realized_pnl or 0.0) - l.charges > 0)  # net win
    win_rate = round((wins / len(closed_lots)) * 100, 1) if closed_lots else 0.0

    held_counts: dict[str, int] = {}
    for lot in active_lots:
        held_counts[lot.symbol] = held_counts.get(lot.symbol, 0) + 1

    quote_rows = [
        {
            **q,
            "held_slots": held_counts.get(q["symbol"], 0),
        }
        for q in quotes
    ]
    quotes_updated_at = max((q["updated_at"] for q in quotes), default=None)

    return {
        "mode": mode,
        "db_exists": db is not None,
        "db_path": str(db_path),
        "total_capital": cfg.total_capital,
        "effective_capital": round(effective_capital, 2),
        "total_equity": total_equity,
        "total_return_pct": total_return_pct,
        "realized_pnl": realized_pnl,
        "total_charges": total_charges,
        "net_realized_pnl": round(realized_pnl - closed_charges, 2),
        "closed_charges": closed_charges,
        "unrealized_pnl": unrealized_pnl,
        "unrealized_pct": unrealized_pct,
        "invested": invested,
        "market_value": market_value,
        "cash": cash,
        "slots_used": len(active_lots),
        "open_count": len(open_lots),
        "pending_count": len(pending_lots),
        "total_slots": cfg.total_slots,
        "slot_amount": slot_amount,
        "closed_count": len(closed_lots),
        "win_rate": win_rate,
        "missing_ltp_count": missing_ltp_count,
        "quotes": quote_rows,
        "quotes_updated_at": quotes_updated_at,
        "snapshots": snapshots,
        "equity_chart": {
            "dates": [s["snap_date"] for s in snapshots],
            "equity": [s["total_equity"] for s in snapshots],
            "invested": [s["invested"] for s in snapshots],
            "capital": [s["total_capital"] for s in snapshots],
        },
    }


def get_open_lots(db: Database | None, cfg: Settings, mode: str, db_path: Path) -> dict[str, Any]:
    active_lots = db.lots(ACTIVE_LOT_STATES) if db else []
    ltps = db.latest_ltps() if db else {}
    quotes = db.latest_quotes() if db else []
    quotes_updated_at = max((q["updated_at"] for q in quotes), default=None)

    rows: list[dict[str, Any]] = []
    total_cost = 0.0
    total_market_value = 0.0
    total_unrealized = 0.0
    has_any_unrealized = False
    open_count = 0
    pending_count = 0

    for lot in active_lots:
        if lot.status == LOT_OPEN:
            open_count += 1
        else:
            pending_count += 1

        cost = round(lot.cost, 2)
        total_cost += cost
        ltp = ltps.get(lot.symbol)

        if ltp is not None and ltp > 0 and lot.status == LOT_OPEN:
            mv = round(lot.quantity * ltp, 2)
            upnl = round((ltp - lot.buy_price) * lot.quantity, 2)
            upnl_pct = round(((ltp - lot.buy_price) / lot.buy_price) * 100, 2) if lot.buy_price > 0 else 0.0
            total_unrealized += upnl
            has_any_unrealized = True
        else:
            mv = cost
            upnl = None
            upnl_pct = None

        total_market_value += mv

        dist_pct: float | None = None
        progress_pct: float | None = None
        if lot.target_price and ltp is not None and ltp > 0:
            dist_pct = round(((lot.target_price - ltp) / ltp) * 100, 2)
            denom = lot.target_price - lot.buy_price
            if denom > 0:
                raw_prog = ((ltp - lot.buy_price) / denom) * 100
                progress_pct = round(max(0.0, min(100.0, raw_prog)), 1)
            else:
                progress_pct = 100.0

        rows.append({
            "id": lot.id,
            "symbol": lot.symbol,
            "status": lot.status,
            "buy_date": lot.buy_date.isoformat(),
            "quantity": lot.quantity,
            "buy_price": lot.buy_price,
            "cost": cost,
            "ltp": ltp,
            "market_value": mv if upnl is not None else None,
            "unrealized_pnl": upnl,
            "unrealized_pct": upnl_pct,
            "target_price": lot.target_price,
            "dist_to_target_pct": dist_pct,
            "progress_pct": progress_pct,
            "gtt_id": lot.gtt_id,
            "sell_order_id": lot.sell_order_id,
            "buy_order_id": lot.buy_order_id,
            "charges": lot.charges,
        })

    rows.sort(key=lambda r: (r["buy_date"], r["id"]), reverse=True)
    return {
        "mode": mode,
        "db_exists": db is not None,
        "db_path": str(db_path),
        "target_profit_pct": cfg.target_profit_pct,
        "lots": rows,
        "open_count": open_count,
        "pending_count": pending_count,
        "total_cost": round(total_cost, 2),
        "total_market_value": round(total_market_value, 2),
        "total_unrealized_pnl": round(total_unrealized, 2) if has_any_unrealized else None,
        "quotes_updated_at": quotes_updated_at,
    }


def _closed_row(lot: Lot, cfg: Settings | None = None) -> dict[str, Any]:
    cost = round(lot.cost, 2)
    sell_price = lot.sell_price or 0.0
    pnl = round(lot.realized_pnl or 0.0, 2)  # gross
    charges = round(lot.charges or 0.0, 2)
    net_pnl = round(pnl - charges, 2)
    ret_pct = round((pnl / cost) * 100, 2) if cost > 0 else 0.0
    net_ret_pct = round((net_pnl / cost) * 100, 2) if cost > 0 else 0.0
    hold_days = (lot.sell_date - lot.buy_date).days if lot.sell_date else None
    return {
        "id": lot.id,
        "symbol": lot.symbol,
        "status": lot.status,
        "quantity": lot.quantity,
        "buy_price": lot.buy_price,
        "buy_date": lot.buy_date.isoformat(),
        "target_price": lot.target_price,
        "sell_price": sell_price,
        "sell_date": lot.sell_date.isoformat() if lot.sell_date else "",
        "cost": cost,
        "sell_value": round(sell_price * lot.quantity, 2),
        "charges": charges,
        "realized_pnl": pnl,
        "net_pnl": net_pnl,
        "return_pct": ret_pct,
        "net_return_pct": net_ret_pct,
        "hold_days": hold_days,
        "buy_order_id": lot.buy_order_id or "",
        "gtt_id": lot.gtt_id or "",
        "sell_order_id": lot.sell_order_id or "",
        "notes": redact(lot.notes, cfg),
    }


def get_closed_trades(
    db: Database | None, mode: str, db_path: Path, cfg: Settings | None = None
) -> dict[str, Any]:
    closed_lots = db.lots([LOT_CLOSED]) if db else []
    rows = [_closed_row(l, cfg) for l in closed_lots]
    rows.sort(key=lambda r: (r["sell_date"], r["id"]), reverse=True)

    wins = sum(1 for r in rows if r["net_pnl"] > 0)  # a win must be positive after charges
    total_pnl = round(sum(r["realized_pnl"] for r in rows), 2)
    total_charges = round(sum(r["charges"] for r in rows), 2)
    avg_ret = round(sum(r["return_pct"] for r in rows) / len(rows), 2) if rows else 0.0
    hold_vals = [r["hold_days"] for r in rows if r["hold_days"] is not None]
    avg_hold = round(sum(hold_vals) / len(hold_vals), 1) if hold_vals else None

    return {
        "mode": mode,
        "db_exists": db is not None,
        "db_path": str(db_path),
        "trades": rows,
        "trade_count": len(rows),
        "win_count": wins,
        "win_rate": round((wins / len(rows)) * 100, 1) if rows else 0.0,
        "total_realized_pnl": total_pnl,
        "total_charges": total_charges,
        "total_net_pnl": round(total_pnl - total_charges, 2),
        "avg_return_pct": avg_ret,
        "avg_hold_days": avg_hold,
    }


def get_daily_runs(
    db: Database | None,
    mode: str,
    db_path: Path,
    limit: int = 100,
    cfg: Settings | None = None,
) -> dict[str, Any]:
    raw_runs = db.recent_runs(limit=limit) if db else []
    runs = [
        {
            **r,
            "message": redact(r.get("message"), cfg),
            "decision_summary": redact(_decision_summary(r.get("decision")), cfg),
        }
        for r in raw_runs
    ]
    return {
        "mode": mode,
        "db_exists": db is not None,
        "db_path": str(db_path),
        "runs": runs,
    }
