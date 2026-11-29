"""Telegram notifications and message formatting."""
from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING

import requests

from .utils import fmt_inr

if TYPE_CHECKING:  # pragma: no cover
    from .runner import RunOutcome

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4096


def _e(s: object) -> str:
    return html.escape(str(s), quote=False)


def build_summary(o: "RunOutcome", top_n: int = 5) -> str:
    title = "🛒 ETF Shop" if o.kind == "daily" else "🔄 ETF Shop reconcile"
    lines = [f"<b>{title}</b> · {o.run_date:%a %d %b %Y} · <b>{o.mode}</b>"]

    if o.ranked:
        lines.append(f"\n<b>Top {min(top_n, len(o.ranked))} · fall from 52W high</b>")
        rows = [f"{'#':<2} {'ETF':<11} {'LTP':>8} {'Fall%':>6} {'Slots':>5}"]
        for r in o.ranked[:top_n]:
            rows.append(f"{r.rank:<2} {r.symbol:<11} {r.ltp:>8.2f} {r.fall_pct:>6.2f} "
                        f"{o.held_counts.get(r.symbol, 0):>5}")
        lines.append("<pre>" + _e("\n".join(rows)) + "</pre>")

    lines.append("<b>Today</b>")
    actions: list[str] = []
    d = o.decision
    if o.order_id and d and d.is_buy:
        actions.append(f"🟢 BUY {d.quantity} × {_e(d.symbol)} @ {fmt_inr(d.limit_price)} "
                       f"LIMIT CNC (P{d.priority}) · order <code>{_e(o.order_id)}</code>")
    elif o.skipped_reason:
        actions.append(f"⏸ {_e(o.skipped_reason)}")
    elif d is not None:
        actions.append(f"⏸ {_e(d.reason)}")
    for s in o.report.buys_filled:
        actions.append(f"✅ Filled: {_e(s)}")
    for s in o.report.buys_cancelled:
        actions.append(f"❌ Buy cancelled: {_e(s)}")
    for s in o.report.exit_orders:
        actions.append(f"🎯 {_e(s)}")
    for x in o.report.exits:
        actions.append(f"💰 EXIT {_e(x.symbol)} {x.quantity}: {fmt_inr(x.buy_price)} → "
                       f"{fmt_inr(x.sell_price)} = <b>{fmt_inr(x.pnl, sign=True)}</b>")
    lines.extend(actions or ["No actions"])

    lines.append("\n<b>Portfolio</b>")
    lines.append(f"Slots <b>{o.slots_used}/{o.total_slots}</b> · slot {fmt_inr(o.slot_amount)}")
    lines.append(f"Realized P&amp;L: <b>{fmt_inr(o.realized_pnl, sign=True)}</b>")

    warnings = o.warnings + o.report.warnings
    if warnings:
        lines.append("\n⚠️ <b>Warnings</b>")
        lines.extend(f"• {_e(w)}" for w in warnings)

    text = "\n".join(lines)
    if len(text) > TELEGRAM_LIMIT:
        text = text[: TELEGRAM_LIMIT - 20] + "\n…(truncated)"
    return text


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, session: requests.Session | None = None,
                 timeout: float = 15):
        self.token = token
        self.chat_id = chat_id
        self.session = session or requests.Session()
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str, parse_mode: str = "HTML") -> bool:
        if not self.enabled:
            log.info("Telegram not configured; message:\n%s", text)
            return False
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": text[:TELEGRAM_LIMIT],
                   "parse_mode": parse_mode, "disable_web_page_preview": True}
        for attempt in range(1, 4):
            try:
                r = self.session.post(url, json=payload, timeout=self.timeout)
                if r.status_code == 200:
                    return True
                log.warning("Telegram HTTP %s: %s", r.status_code, r.text[:300])
                if r.status_code == 400 and parse_mode:
                    # Formatting problem: fall back to plain text once.
                    payload.pop("parse_mode", None)
                    continue
            except requests.RequestException as exc:
                log.warning("Telegram send failed (attempt %d): %s", attempt, exc)
        return False
