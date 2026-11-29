"""DB concurrency/migration safety, PAPER/LIVE isolation, runner fail-soft, secrets in config."""
import sqlite3
import threading
from datetime import date

import pytest

from etf_bot.broker import PaperBroker
from etf_bot.config import ConfigError, Settings
from etf_bot.constants import LOT_CANCELLED, LOT_CLOSED, LOT_OPEN
from etf_bot.db import BUSY_TIMEOUT_MS, Database
from etf_bot.runner import DailyRunner

from .conftest import FakeMarketData, FakeNotifier

LEGACY_LOTS = """
CREATE TABLE lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT NOT NULL, status TEXT NOT NULL,
    quantity INTEGER NOT NULL, buy_price REAL NOT NULL, buy_order_id TEXT, buy_date TEXT NOT NULL,
    target_price REAL, gtt_id TEXT, sell_order_id TEXT, sell_price REAL, sell_date TEXT,
    realized_pnl REAL, is_paper INTEGER NOT NULL DEFAULT 0, notes TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
INSERT INTO lots(symbol,status,quantity,buy_price,buy_date,sell_price,sell_date,realized_pnl,
                 is_paper,created_at,updated_at)
VALUES ('NIFTYBEES','CLOSED',10,100.0,'2026-01-02',106.0,'2026-02-02',60.0,0,'t','t');
"""


# ---- database ----------------------------------------------------------------------------
def test_legacy_db_migrates_without_data_loss_and_is_idempotent(tmp_path):
    path = tmp_path / "legacy.db"
    raw = sqlite3.connect(path)
    raw.executescript(LEGACY_LOTS)
    raw.close()
    for _ in range(2):  # second open must be a no-op
        d = Database(path, paper=False)
        (lot,) = d.lots()
        assert lot.symbol == "NIFTYBEES" and lot.realized_pnl == 60.0 and lot.charges == 0.0
        assert d.realized_pnl() == 60.0
        tables = {r["name"] for r in d.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"latest_quotes", "portfolio_snapshots", "daily_runs", "kv"} <= tables
        d.close()


def test_migration_tolerates_concurrent_alter(tmp_path, monkeypatch):
    """Web and cron opening an old DB at the same time must not crash on 'duplicate column'."""
    path = tmp_path / "legacy.db"
    raw = sqlite3.connect(path)
    raw.executescript(LEGACY_LOTS)
    raw.close()
    d = Database(path, paper=False)
    # Simulate the race: our PRAGMA check saw no column, but someone else already added it.
    real = d.conn

    class Racy:
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, *a):
            if sql.startswith("PRAGMA table_info"):
                return real.execute("SELECT 'id' AS name")
            return real.execute(sql, *a)

    d.conn = Racy()
    d._migrate()  # must not raise
    d.conn = real
    d.close()


def test_file_db_uses_wal_and_30s_busy_timeout(tmp_path):
    d = Database(tmp_path / "x.db", paper=True)
    assert d.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert d.conn.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_MS == 30_000
    d.close()


def test_reader_not_blocked_while_writer_holds_lock(tmp_path):
    path = tmp_path / "x.db"
    writer = Database(path, paper=True)
    reader = Database(path, paper=True)
    writer.create_lot(symbol="A", quantity=1, buy_price=10, buy_date=date(2026, 1, 1),
                      status=LOT_OPEN)
    writer.conn.execute("BEGIN IMMEDIATE")  # cron mid-write
    writer.conn.execute("UPDATE lots SET quantity=2")
    try:
        assert len(reader.lots()) == 1  # WAL: read sees last committed state instantly
        assert reader.lots()[0].quantity == 1
    finally:
        writer.conn.rollback()
        writer.close()
        reader.close()


def test_shared_connection_is_thread_safe(tmp_path):
    d = Database(tmp_path / "x.db", paper=True)
    for i in range(20):
        d.create_lot(symbol=f"S{i}", quantity=1, buy_price=1, buy_date=date(2026, 1, 1),
                     status=LOT_OPEN)
    errors: list[Exception] = []

    def work(n):
        try:
            for _ in range(50):
                assert len(d.lots()) >= 20
                d.save_latest_quotes([{"symbol": f"S{n}", "ltp": 1, "high_52w": 2,
                                       "fall_pct": 50}])
                d.latest_quotes()
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    d.close()
    assert not errors


def test_paper_live_isolation_for_quotes_and_snapshots(tmp_path):
    path = tmp_path / "shared.db"  # worst case: both modes pointed at one file
    paper, live = Database(path, paper=True), Database(path, paper=False)
    paper.save_latest_quotes([{"symbol": "A", "ltp": 1, "high_52w": 2, "fall_pct": 50}])
    paper.save_portfolio_snapshot(date(2026, 1, 1), total_capital=1, invested=0, market_value=0,
                                  cash=1, realized_pnl=0, unrealized_pnl=0, total_equity=1,
                                  slots_used=0, total_slots=40)
    paper.create_lot(symbol="A", quantity=1, buy_price=1, buy_date=date(2026, 1, 1),
                     status=LOT_CLOSED, charges=5)
    assert live.latest_quotes() == [] and live.latest_ltps() == {}
    assert live.portfolio_snapshots() == [] and live.lots() == []
    assert live.total_charges() == 0.0
    assert paper.latest_ltps() == {"A": 1.0}
    paper.close()
    live.close()


def test_default_paper_and_live_paths_differ():
    for dry in (True, False):
        cfg = Settings.from_env({"DRY_RUN": str(dry).lower()})
        assert cfg.db_path_for(paper=True) != cfg.db_path_for(paper=False)
        assert cfg.db_path_for(paper=True).name == "etf_shop_paper.db"
        assert cfg.db_path_for(paper=False).name == "etf_shop.db"


# ---- runner: dashboard writes never break trading -----------------------------------------
def _runner(cfg, db, snapshots, now):
    return DailyRunner(cfg, db, PaperBroker(db), FakeMarketData(snapshots), FakeNotifier(),
                       clock=lambda: now, sleep=lambda s: None)


def test_snapshot_failure_does_not_abort_run(cfg, db, snapshots, market_time, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "save_portfolio_snapshot", boom)
    monkeypatch.setattr(db, "save_latest_quotes", boom)
    runner = _runner(cfg, db, snapshots, market_time)
    out = runner.run()
    assert out.order_id is not None  # the buy still happened
    assert runner.notifier.messages  # and the user was still notified


def test_snapshot_uses_stored_ltp_for_symbols_missing_today(cfg, db, market_time):
    db.save_latest_quotes([{"symbol": "ITBEES", "ltp": 50.0, "high_52w": 60, "fall_pct": 16}])
    db.create_lot(symbol="ITBEES", quantity=10, buy_price=40.0, buy_date=date(2026, 11, 1),
                  status=LOT_OPEN, charges=3.0)
    runner = _runner(cfg, db, [], market_time)
    runner._ltps = {"NIFTYBEES": 270.0}  # partial feed: ITBEES missing today
    from etf_bot.runner import RunOutcome

    runner._write_snapshot(RunOutcome(run_date=market_time.date(), mode="PAPER"))
    (snap,) = db.portfolio_snapshots()
    assert snap["market_value"] == 500.0 and snap["unrealized_pnl"] == 100.0
    assert snap["cash"] == pytest.approx(100_000 - 400 - 3)  # charges paid reduce cash
    assert snap["total_equity"] == pytest.approx(100_000 + 100 - 3)


# ---- config secrets -------------------------------------------------------------------------
def test_settings_repr_hides_secrets():
    cfg = Settings.from_env({
        "KITE_API_SECRET": "apisecretXYZ", "KITE_PASSWORD": "kitepassXYZ",
        "KITE_TOTP_SECRET": "JBSWY3DPEHPK3PXP", "TELEGRAM_BOT_TOKEN": "123:tgtokenXYZ",
        "UI_PASSWORD": "uipassXYZ", "UI_SESSION_SECRET": "sessXYZ",
        "HTTPS_PROXY": "http://u:proxypassXYZ@h:3128",
    })
    text = repr(cfg)
    for secret in ("apisecretXYZ", "kitepassXYZ", "JBSWY3DPEHPK3PXP", "tgtokenXYZ",
                   "uipassXYZ", "sessXYZ", "proxypassXYZ"):
        assert secret not in text


def test_web_settings_parse_and_validate():
    cfg = Settings.from_env({})
    assert cfg.web_host == "127.0.0.1" and cfg.web_port == 8080 and not cfg.ui_cookie_secure
    cfg = Settings.from_env({"WEB_HOST": "0.0.0.0", "WEB_PORT": "9000", "UI_COOKIE_SECURE": "true"})
    assert (cfg.web_host, cfg.web_port, cfg.ui_cookie_secure) == ("0.0.0.0", 9000, True)
    with pytest.raises(ConfigError, match="WEB_PORT"):
        Settings.from_env({"WEB_PORT": "70000"}).validate()


def test_cancelled_lots_never_count(db):
    db.create_lot(symbol="A", quantity=0, buy_price=10, buy_date=date(2026, 1, 1),
                  status=LOT_CANCELLED)
    assert db.active_slot_count() == 0 and db.realized_pnl() == 0.0
