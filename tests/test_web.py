"""Web dashboard: auth, XSS, CSV injection, headers, mode isolation, P&L math, CLI binding."""
import csv
import io
import sys
import types
from datetime import date

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
import anyio  # noqa: E402
import httpx  # noqa: E402
from fastapi.testclient import TestClient as _StarletteTestClient  # noqa: E402

from etf_bot import cli  # noqa: E402
from etf_bot.config import ConfigError, Settings  # noqa: E402
from etf_bot.constants import LOT_CANCELLED, LOT_CLOSED, LOT_OPEN, LOT_PENDING_BUY  # noqa: E402
from etf_bot.db import Database  # noqa: E402
from etf_bot.web.app import (  # noqa: E402
    SESSION_COOKIE,
    LoginRateLimiter,
    _sign_session,
    _verify_session,
    check_bind_allowed,
    create_app,
    csv_safe,
    is_loopback,
)
from etf_bot.web.queries import get_closed_trades, get_open_lots, get_overview, redact  # noqa: E402



class _AsgiClient:
    """Sync facade over httpx.ASGITransport for starlette<0.40 + httpx>=0.28 (TestClient breaks)."""

    def __init__(self, app, base_url="http://testserver"):
        self._c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)
        self.cookies = self._c.cookies

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        anyio.run(self._c.aclose)

    def request(self, method, url, follow_redirects=True, **kw):
        async def go():
            return await self._c.request(method, url, follow_redirects=follow_redirects, **kw)
        return anyio.run(go)

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


def TestClient(app, base_url="http://testserver"):  # noqa: N802
    try:
        return _StarletteTestClient(app, base_url=base_url)
    except TypeError:
        return _AsgiClient(app, base_url=base_url)


PW = "correct horse battery"
XSS = '<script>alert("x")</script>'


@pytest.fixture
def wcfg(tmp_path):
    return Settings(dry_run=True, total_capital=100_000, ui_password=PW,
                    db_path=tmp_path / "etf_shop_paper.db")


@pytest.fixture
def dbs():
    paper, live = Database(":memory:", paper=True), Database(":memory:", paper=False)
    yield paper, live
    paper.close()
    live.close()


@pytest.fixture
def client(wcfg, dbs):
    app = create_app(wcfg, paper_db=dbs[0], live_db=dbs[1])
    with TestClient(app) as c:
        yield c


def login(c, pw=PW):
    return c.post("/login", data={"password": pw}, follow_redirects=False)


# ---- auth ------------------------------------------------------------------------------------
def test_requires_password_to_start(wcfg):
    with pytest.raises(ConfigError):
        create_app(Settings(ui_password=""))


@pytest.mark.parametrize("path", ["/", "/partials/overview", "/partials/open-lots",
                                  "/partials/closed-trades", "/partials/daily-runs",
                                  "/export/closed.csv"])
def test_pages_redirect_when_unauthenticated(client, path):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_api_unauthenticated_is_401(client):
    assert client.get("/api/equity-curve").status_code == 401


def test_wrong_and_non_ascii_password_rejected_without_500(client):
    assert login(client, "nope").status_code == 401
    assert login(client, "pässwörd✓").status_code == 401  # str compare_digest would TypeError
    r = client.post("/login", content=b"password=%FF%FE\xff",
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 401


def test_non_ascii_password_can_log_in(wcfg, dbs):
    app = create_app(Settings(ui_password="pässwörd✓"), paper_db=dbs[0], live_db=dbs[1])
    with TestClient(app) as c:
        assert login(c, "pässwörd✓").status_code == 303


def test_oversized_login_body_rejected(client):
    assert client.post("/login", data={"password": "x" * 10_000}).status_code == 413


def test_login_sets_hardened_cookie_and_grants_access(client):
    r = login(client)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert "secure" not in cookie  # plain http on localhost
    assert client.get("/").status_code == 200


def test_cookie_secure_over_https(wcfg, dbs):
    app = create_app(wcfg, paper_db=dbs[0], live_db=dbs[1])
    with TestClient(app, base_url="https://dash.example") as c:
        r = login(c)
        assert "secure" in r.headers["set-cookie"].lower()
        assert "strict-transport-security" in c.get("/health").headers


def test_rate_limit_locks_out_after_failures(wcfg, dbs):
    app = create_app(wcfg, paper_db=dbs[0], live_db=dbs[1],
                     limiter=LoginRateLimiter(max_failures=3, window_seconds=60))
    with TestClient(app) as c:
        for _ in range(3):
            assert login(c, "bad").status_code == 401
        assert login(c).status_code == 429  # even the right password is refused while locked


def test_rate_limiter_window_expires():
    lim = LoginRateLimiter(max_failures=2, window_seconds=10)
    lim.failure("ip", now=0)
    lim.failure("ip", now=1)
    assert lim.blocked("ip", now=5)
    assert not lim.blocked("ip", now=12)


def test_session_token_tamper_and_expiry():
    key, other = b"k" * 32, b"o" * 32
    tok = _sign_session(key, ttl_seconds=60, now=1000)
    assert _verify_session(tok, key, now=1010)
    assert not _verify_session(tok, key, now=1061)  # expired
    assert not _verify_session(tok, other, now=1010)  # wrong key (password/secret changed)
    exp, sig = tok.split(".")
    assert not _verify_session(f"{int(exp) + 999}.{sig}", key, now=1010)  # extended exp
    assert not _verify_session("garbage", key) and not _verify_session(None, key)


def test_forged_cookie_rejected(client):
    client.cookies.set(SESSION_COOKIE, "9999999999.deadbeef")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_logout_clears_cookie(client):
    login(client)
    r = client.post("/logout", follow_redirects=False)
    assert r.status_code == 303 and SESSION_COOKIE in r.headers["set-cookie"]


def test_security_headers_and_no_docs(client):
    r = client.get("/login")
    assert "script-src" not in r.headers["content-security-policy"]
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
    for p in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(p).status_code == 404


# ---- rendering, XSS, secrets -------------------------------------------------------------
def _populate(db: Database):
    db.create_lot(symbol="ITBEES", quantity=10, buy_price=40.0, buy_date=date(2026, 11, 1),
                  status=LOT_OPEN, target_price=42.40)
    db.create_lot(symbol="GOLDBEES", quantity=5, buy_price=100.0, buy_date=date(2026, 11, 2),
                  status=LOT_PENDING_BUY)
    cid = db.create_lot(symbol="NIFTYBEES", quantity=4, buy_price=250.0,
                        buy_date=date(2026, 10, 1), status=LOT_OPEN, notes=XSS)
    db.update_lot(cid, status=LOT_CLOSED, sell_price=265.0, sell_date=date(2026, 10, 20),
                  realized_pnl=60.0, charges=10.0)
    db.save_latest_quotes([{"symbol": "ITBEES", "ltp": 41.0, "high_52w": 50, "fall_pct": 18,
                            "rank": 1}])
    db.begin_run(date(2026, 11, 2))
    db.update_run(date(2026, 11, 2), message=f"error {XSS} token access_token=abc123secret",
                  decision='["not", "a", "dict"]')


@pytest.mark.parametrize("tab", ["overview", "open-lots", "closed-trades", "daily-runs", "bogus"])
def test_tabs_render_empty_and_populated(client, dbs, tab):
    login(client)
    assert client.get(f"/?tab={tab}").status_code == 200
    _populate(dbs[0])
    r = client.get(f"/?tab={tab}&mode=paper")
    assert r.status_code == 200
    assert "<script>" not in r.text  # autoescaped


def test_xss_and_secrets_escaped_in_runs_and_notes(client, dbs):
    _populate(dbs[0])
    login(client)
    runs = client.get("/?tab=daily-runs").text
    assert "&lt;script&gt;" in runs and "abc123secret" not in runs
    closed = client.get("/?tab=closed-trades").text
    assert "&lt;script&gt;" in closed


def test_ui_password_never_rendered(client, dbs):
    dbs[0].begin_run(date(2026, 11, 3))
    dbs[0].update_run(date(2026, 11, 3), message=f"leaked {PW}")
    login(client)
    assert PW not in client.get("/?tab=daily-runs").text


def test_missing_db_file_renders_warning(wcfg):
    app = create_app(wcfg)  # no injected DBs and no files on disk
    with TestClient(app) as c:
        login(c)
        r = c.get("/?mode=LIVE")
        assert r.status_code == 200 and "No LIVE database yet" in r.text
        assert not wcfg.db_path_for(paper=False).exists()  # viewing must not create it


def test_mode_isolation_in_views(client, dbs):
    _populate(dbs[0])  # paper only
    login(client)
    assert "ITBEES" in client.get("/?mode=PAPER&tab=open-lots").text
    live = client.get("/?mode=LIVE&tab=open-lots").text
    assert "ITBEES" not in live and "No open or pending lots" in live
    assert client.get("/api/equity-curve?mode=LIVE").json()["equity"] == []


# ---- CSV ----------------------------------------------------------------------------------
def test_csv_formula_injection_escaped(client, dbs):
    lid = dbs[0].create_lot(symbol="A", quantity=1, buy_price=10, buy_date=date(2026, 1, 1),
                            status=LOT_OPEN, notes='=HYPERLINK("http://evil","x")')
    dbs[0].update_lot(lid, status=LOT_CLOSED, sell_price=9, sell_date=date(2026, 1, 5),
                      realized_pnl=-1.0)
    login(client)
    r = client.get("/export/closed.csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    (row,) = list(csv.DictReader(io.StringIO(r.text)))
    assert row["notes"].startswith("'=")
    assert row["realized_pnl"] == "-1.0"  # numbers are not mangled


@pytest.mark.parametrize("v,out", [("=1+1", "'=1+1"), ("+x", "'+x"), ("-x", "'-x"),
                                   ("@SUM", "'@SUM"), ("ok", "ok"), (-5.0, -5.0), (None, None)])
def test_csv_safe(v, out):
    assert csv_safe(v) == out


def test_redact():
    assert "pw" not in redact("proxy http://user:pw@host:3128 failed")
    assert "s3cr3t" not in redact('{"access_token": "s3cr3t"}')
    cfg = Settings(kite_password="kitepass123")
    assert redact("bad kitepass123", cfg) == "bad ***"


# ---- financial math -----------------------------------------------------------------------
def test_overview_zero_lots(wcfg):
    d = get_overview(None, wcfg, "PAPER", wcfg.db_path)
    assert d["unrealized_pnl"] == 0 and d["unrealized_pct"] == 0 and d["win_rate"] == 0
    assert d["cash"] == 100_000 and d["total_equity"] == 100_000 and d["slots_used"] == 0
    assert d["slot_amount"] == 2500.0


def test_overview_math_with_charges_missing_quotes_and_pending(wcfg, db):
    db.create_lot(symbol="A", quantity=10, buy_price=100, buy_date=date(2026, 1, 1),
                  status=LOT_OPEN, charges=2.0)  # quoted
    db.create_lot(symbol="B", quantity=5, buy_price=200, buy_date=date(2026, 1, 1),
                  status=LOT_OPEN)  # no quote
    db.create_lot(symbol="C", quantity=3, buy_price=50, buy_date=date(2026, 1, 1),
                  status=LOT_PENDING_BUY)  # partial/pending
    db.create_lot(symbol="D", quantity=0, buy_price=50, buy_date=date(2026, 1, 1),
                  status=LOT_CANCELLED, charges=99.0)
    win = db.create_lot(symbol="E", quantity=10, buy_price=100, buy_date=date(2026, 1, 1),
                        status=LOT_OPEN)
    db.update_lot(win, status=LOT_CLOSED, sell_price=106, sell_date=date(2026, 1, 9),
                  realized_pnl=60.0, charges=5.0)
    loss = db.create_lot(symbol="F", quantity=10, buy_price=100, buy_date=date(2026, 1, 1),
                         status=LOT_OPEN)  # gross +1 but net loss after charges
    db.update_lot(loss, status=LOT_CLOSED, sell_price=100.1, sell_date=date(2026, 1, 9),
                  realized_pnl=1.0, charges=3.0)
    db.save_latest_quotes([{"symbol": "A", "ltp": 110, "high_52w": 120, "fall_pct": 8}])

    d = get_overview(db, wcfg, "PAPER", wcfg.db_path)
    assert d["slots_used"] == 3 and d["open_count"] == 2 and d["pending_count"] == 1
    assert d["invested"] == 1000 + 1000 + 150
    assert d["unrealized_pnl"] == 100.0 and d["unrealized_pct"] == 10.0  # only priced lot
    assert d["missing_ltp_count"] == 1
    assert d["market_value"] == 1100 + 1000 + 150
    assert d["realized_pnl"] == 61.0
    assert d["closed_charges"] == 8.0 and d["net_realized_pnl"] == 53.0
    assert d["total_charges"] == 2 + 99 + 5 + 3
    assert d["cash"] == pytest.approx(100_000 + 61 - 109 - 2150)
    assert d["total_equity"] == pytest.approx(100_000 + 61 - 109 + 100)
    assert d["win_rate"] == 50.0  # E wins, F is a net loss


def test_open_lots_distance_to_target(wcfg, db):
    db.create_lot(symbol="A", quantity=10, buy_price=100, buy_date=date(2026, 1, 1),
                  status=LOT_OPEN, target_price=106.0)
    db.create_lot(symbol="B", quantity=1, buy_price=100, buy_date=date(2026, 1, 1),
                  status=LOT_OPEN, target_price=106.0)  # no quote
    db.save_latest_quotes([{"symbol": "A", "ltp": 103, "high_52w": 120, "fall_pct": 14}])
    rows = {r["symbol"]: r for r in get_open_lots(db, wcfg, "PAPER", wcfg.db_path)["lots"]}
    assert rows["A"]["dist_to_target_pct"] == pytest.approx(2.91, abs=0.01)
    assert rows["A"]["progress_pct"] == 50.0
    assert rows["B"]["dist_to_target_pct"] is None and rows["B"]["unrealized_pnl"] is None


def test_closed_trades_net_figures(wcfg, db):
    lid = db.create_lot(symbol="A", quantity=10, buy_price=100, buy_date=date(2026, 1, 1),
                        status=LOT_OPEN)
    db.update_lot(lid, status=LOT_CLOSED, sell_price=106, sell_date=date(2026, 1, 11),
                  realized_pnl=60.0, charges=10.0)
    d = get_closed_trades(db, "PAPER", wcfg.db_path, wcfg)
    (t,) = d["trades"]
    assert t["net_pnl"] == 50.0 and t["net_return_pct"] == 5.0 and t["hold_days"] == 10
    assert d["total_net_pnl"] == 50.0 and d["win_rate"] == 100.0


# ---- binding / CLI ------------------------------------------------------------------------
@pytest.mark.parametrize("host,ok", [("127.0.0.1", True), ("localhost", True), ("::1", True),
                                     ("[::1]", True), ("0.0.0.0", False), ("10.0.0.5", False),
                                     ("example.com", False)])
def test_is_loopback(host, ok):
    assert is_loopback(host) is ok


def test_check_bind_allowed():
    with pytest.raises(ConfigError):
        check_bind_allowed(Settings(ui_password=""), "127.0.0.1")
    check_bind_allowed(Settings(ui_password="short"), "127.0.0.1")
    with pytest.raises(ConfigError, match="12"):
        check_bind_allowed(Settings(ui_password="short"), "0.0.0.0")
    check_bind_allowed(Settings(ui_password="x" * 12), "0.0.0.0")


def _fake_uvicorn(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "uvicorn",
                        types.SimpleNamespace(run=lambda app, **kw: calls.append(kw)))
    return calls


def _env(tmp_path, **extra):
    env = tmp_path / ".env"
    lines = {"DRY_RUN": "true", "DB_PATH": str(tmp_path / "p_paper.db"),
             "LOG_DIR": str(tmp_path / "logs"), "TELEGRAM_BOT_TOKEN": "", **extra}
    env.write_text("\n".join(f"{k}={v}" for k, v in lines.items()))
    return str(env)


@pytest.fixture
def clean_env(monkeypatch):
    for k in ("UI_PASSWORD", "WEB_HOST", "WEB_PORT", "DRY_RUN", "DB_PATH", "LOG_DIR",
              "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)


def test_cli_web_defaults_to_localhost(tmp_path, monkeypatch, clean_env):
    calls = _fake_uvicorn(monkeypatch)
    rc = cli.main(["--env-file", _env(tmp_path, UI_PASSWORD="pw"), "web"])
    assert rc == 0 and calls[0]["host"] == "127.0.0.1" and calls[0]["port"] == 8080


def test_cli_web_fails_closed_without_password(tmp_path, monkeypatch, clean_env):
    calls = _fake_uvicorn(monkeypatch)
    assert cli.main(["--env-file", _env(tmp_path), "web"]) == cli.EXIT_CONFIG
    assert not calls


def test_cli_web_refuses_public_bind_with_weak_password(tmp_path, monkeypatch, clean_env):
    calls = _fake_uvicorn(monkeypatch)
    rc = cli.main(["--env-file", _env(tmp_path, UI_PASSWORD="short"), "web", "--host", "0.0.0.0"])
    assert rc == cli.EXIT_CONFIG and not calls


def test_equity_curve_svg_renders(client, dbs):
    for i, eq in enumerate((100_000, 101_500, 99_000)):
        dbs[0].save_portfolio_snapshot(date(2026, 11, 1 + i), total_capital=100_000, invested=0,
                                       market_value=0, cash=eq, realized_pnl=0,
                                       unrealized_pnl=eq - 100_000, total_equity=eq,
                                       slots_used=0, total_slots=40)
    login(client)
    r = client.get("/?tab=overview")
    assert r.status_code == 200 and "<polyline" in r.text and "2026-11-01" in r.text
    assert client.get("/api/equity-curve").json()["equity"] == [100_000, 101_500, 99_000]
