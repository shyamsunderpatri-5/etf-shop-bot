"""Command-line entry point: ``python -m etf_bot <command>``."""
from __future__ import annotations

import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import ConfigError, Settings
from .constants import LOT_CANCELLED, LOT_OPEN, LOT_PENDING_BUY
from .db import Database
from .market_calendar import is_trading_day, load_holidays
from .notifier import TelegramNotifier
from .ranking import rank_etfs
from .utils import fmt_inr, target_price, today_ist

log = logging.getLogger("etf_bot")

EXIT_OK, EXIT_FAIL, EXIT_CONFIG = 0, 1, 2


def setup_logging(log_dir: Path, verbose: bool = False) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    fh = RotatingFileHandler(log_dir / "etf_bot.log", maxBytes=2_000_000, backupCount=10,
                             encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)
    for noisy in ("urllib3", "yfinance", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="etf_bot", description="ETF Shop swing-rotation bot (NSE)")
    p.add_argument("--env-file", default=".env", help="path to .env (default: ./.env)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="daily run: reconcile, rank, buy, GTT, notify")
    r.add_argument("--ignore-holiday", action="store_true")
    r.add_argument("--ignore-market-hours", action="store_true",
                   help="allow a live buy outside 09:15–15:25 IST (not recommended)")

    rc = sub.add_parser("reconcile", help="sync fills/GTTs/exits only")
    rc.add_argument("--ignore-holiday", action="store_true")

    sub.add_parser("rank", help="show ranking and decision preview (no orders)")
    sub.add_parser("login", help="test the TOTP login")
    sub.add_parser("status", help="show lots, slots and P&L")

    mf = sub.add_parser("mark-filled", help="manually mark a PENDING_BUY lot as filled")
    mf.add_argument("lot_id", type=int)
    mf.add_argument("--price", type=float, required=True)
    mf.add_argument("--qty", type=int, required=True)

    mc = sub.add_parser("mark-cancelled", help="manually mark a PENDING_BUY lot as cancelled")
    mc.add_argument("lot_id", type=int)

    w = sub.add_parser("web", help="serve the read-only web dashboard (needs UI_PASSWORD)")
    w.add_argument("--host", default=None,
                   help="bind address (default WEB_HOST, 127.0.0.1); non-loopback needs a "
                        "12+ char UI_PASSWORD and should sit behind an HTTPS reverse proxy")
    w.add_argument("--port", type=int, default=None, help="port (default WEB_PORT, 8080)")
    return p


def _build(cfg: Settings, db: Database, need_kite: bool):
    """Create (kite, market_data, broker). Kite login only when needed."""
    from .auth import get_kite  # noqa: PLC0415
    from .broker import KiteBroker, PaperBroker  # noqa: PLC0415
    from .market_data import MarketDataService  # noqa: PLC0415

    kite = None
    wants_kite_quotes = cfg.ltp_source != "yfinance" and cfg.has_kite_credentials
    if not cfg.dry_run or (need_kite and wants_kite_quotes):
        try:
            kite = get_kite(cfg, db)
        except Exception as exc:
            if not cfg.dry_run:
                raise
            log.warning("Paper mode: Kite login failed (%s); using yfinance prices", exc)
    md = MarketDataService(cfg.ltp_source, kite=kite, high_basis=cfg.high_52w_basis)
    broker = PaperBroker(db) if cfg.dry_run else KiteBroker(kite)
    return kite, md, broker


def _check_calendar(cfg: Settings, ignore: bool) -> bool:
    ok, reason = is_trading_day(today_ist(), load_holidays(cfg.holidays_file))
    if not ok:
        if ignore:
            log.warning("%s; continuing because --ignore-holiday was given", reason)
            return True
        log.info("%s; nothing to do", reason)
    return ok


def _utf8_console() -> None:
    """Windows consoles default to cp1252 and crash on ₹/emoji; force UTF-8 with fallback."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # pragma: no cover
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_console()
    args = _parser().parse_args(argv)
    try:
        from dotenv import load_dotenv  # noqa: PLC0415

        load_dotenv(args.env_file, override=False)
    except ImportError:  # pragma: no cover
        pass
    try:
        cfg = Settings.from_env().validate()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    setup_logging(cfg.log_dir, args.verbose)
    db = Database(cfg.db_path, paper=cfg.dry_run)
    notifier = TelegramNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
    log.info("etf_bot %s | mode=%s | db=%s", args.command, cfg.mode, cfg.db_path)

    try:
        return _dispatch(args, cfg, db, notifier)
    except Exception as exc:
        log.exception("Command %s failed", args.command)
        notifier.send(f"❌ <b>ETF Shop {args.command} failed</b> ({cfg.mode})\n"
                      f"<code>{type(exc).__name__}: {str(exc)[:500]}</code>")
        return EXIT_FAIL
    finally:
        db.close()


def _dispatch(args, cfg: Settings, db: Database, notifier: TelegramNotifier) -> int:
    from .runner import DailyRunner  # noqa: PLC0415

    cmd = args.command
    if cmd in ("run", "reconcile"):
        if not _check_calendar(cfg, args.ignore_holiday):
            return EXIT_OK
        _, md, broker = _build(cfg, db, need_kite=True)
        runner = DailyRunner(cfg, db, broker, md, notifier)
        if cmd == "run":
            out = runner.run(ignore_market_hours=args.ignore_market_hours)
        else:
            out = runner.reconcile_only()
        log.info("Done: order=%s skipped=%s exits=%d warnings=%d", out.order_id,
                 out.skipped_reason, len(out.report.exits),
                 len(out.warnings) + len(out.report.warnings))
        return EXIT_OK

    if cmd == "rank":
        from .strategy import StrategyParams, decide  # noqa: PLC0415

        _, md, _ = _build(cfg, db, need_kite=True)
        snaps, warnings = md.get_snapshots(cfg.watchlist)
        ranked = rank_etfs(snaps)
        lots = db.active_lots_by_symbol()
        print(f"{'#':<3}{'ETF':<12}{'LTP':>10}{'52W High':>10}{'Fall %':>8}{'Slots':>7}  Src")
        src = {s.symbol: s.ltp_source for s in snaps}
        for r in ranked:
            print(f"{r.rank:<3}{r.symbol:<12}{r.ltp:>10.2f}{r.high_52w:>10.2f}"
                  f"{r.fall_pct:>8.2f}{len(lots.get(r.symbol, [])):>7}  {src[r.symbol]}")
        for w in warnings:
            print("WARN:", w)
        capital = cfg.total_capital + (db.realized_pnl() if cfg.compound_profits else 0)
        held = {s: [l.buy_price for l in v] for s, v in lots.items()}
        invested = sum(l.cost for v in lots.values() for l in v)
        d = decide(ranked, held, sum(len(v) for v in lots.values()),
                   round(capital / cfg.total_slots, 2), StrategyParams.from_settings(cfg),
                   capital - invested)
        print("\nDecision preview:", d.action, "|", d.reason)
        if d.is_buy:
            print(f"  BUY {d.quantity} x {d.symbol} LIMIT {d.limit_price:.2f} "
                  f"(value {d.order_value:.2f})")
        return EXIT_OK

    if cmd == "login":
        from .auth import get_kite  # noqa: PLC0415

        kite = get_kite(cfg, db, force_login=True)
        prof = kite.profile()
        print(f"Login OK: {prof.get('user_name')} ({prof.get('user_id')})")
        return EXIT_OK

    if cmd == "status":
        lots = db.lots()
        active = [l for l in lots if l.status in (LOT_PENDING_BUY, LOT_OPEN)]
        print(f"Mode {cfg.mode} | slots {len(active)}/{cfg.total_slots} | "
              f"realized P&L {fmt_inr(db.realized_pnl(), sign=True)}")
        print(f"{'ID':>4} {'Symbol':<11}{'Status':<12}{'Qty':>5}{'Buy':>9}{'Target':>9}"
              f"{'Sell':>9}{'P&L':>10}  Buy date   GTT")
        for l in lots[-50:]:
            print(f"{l.id:>4} {l.symbol:<11}{l.status:<12}{l.quantity:>5}{l.buy_price:>9.2f}"
                  f"{(l.target_price or 0):>9.2f}{(l.sell_price or 0):>9.2f}"
                  f"{(l.realized_pnl or 0):>10.2f}  {l.buy_date}  {l.gtt_id or '-'}")
        print("\nRecent runs:")
        for r in db.recent_runs(7):
            print(f"  {r['run_date']} {r['status']:<14} order={r['order_id'] or '-'} "
                  f"{(r['message'] or '')[:90]}")
        return EXIT_OK

    if cmd in ("mark-filled", "mark-cancelled"):
        lot = db.get_lot(args.lot_id)
        if lot is None or lot.status != LOT_PENDING_BUY:
            print(f"Lot {args.lot_id} not found or not PENDING_BUY", file=sys.stderr)
            return EXIT_FAIL
        if cmd == "mark-filled":
            db.update_lot(lot.id, status=LOT_OPEN, buy_price=args.price, quantity=args.qty,
                          target_price=target_price(args.price, cfg.target_profit_pct,
                                                    cfg.tick_size),
                          notes="manually marked filled")
            print(f"Lot {lot.id} marked OPEN; the next run/reconcile places its GTT")
        else:
            db.update_lot(lot.id, status=LOT_CANCELLED, notes="manually cancelled")
            print(f"Lot {lot.id} marked CANCELLED; slot freed")
        return EXIT_OK

    if cmd == "web":
        return _serve_web(args, cfg, db)

    raise ValueError(f"unknown command {cmd}")


def _serve_web(args, cfg: Settings, db: Database) -> int:
    host = args.host or cfg.web_host
    port = args.port or cfg.web_port
    try:
        from .web.app import check_bind_allowed, create_app, is_loopback  # noqa: PLC0415

        import uvicorn  # noqa: PLC0415
    except ImportError as exc:
        print(f"Web dependencies missing ({exc}); run: pip install -r requirements.txt",
              file=sys.stderr)
        return EXIT_CONFIG
    try:
        check_bind_allowed(cfg, host)  # fail closed before anything listens
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if not is_loopback(host):
        log.warning("Dashboard bound to %s: expose it only via an HTTPS reverse proxy and "
                    "set UI_COOKIE_SECURE=true", host)
    app = create_app(cfg, **{("paper_db" if cfg.dry_run else "live_db"): db})
    log.info("Web dashboard on http://%s:%d (mode %s)", host, port, cfg.mode)
    uvicorn.run(app, host=host, port=port, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", server_header=False, log_config=None)
    return EXIT_OK
