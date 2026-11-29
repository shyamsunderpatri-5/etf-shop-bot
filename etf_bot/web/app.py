"""FastAPI application factory, session auth, and read-only dashboard routes.

Security model (see ARCHITECTURE.md "Web dashboard"):
- strictly read-only: no route writes to the DB or touches the broker;
- single shared password (UI_PASSWORD, required), timing-safe compare, per-client lockout;
- HMAC-signed, expiring, HttpOnly + SameSite=Lax session cookie (Secure on https);
- Jinja2 autoescaping forced on, no JavaScript, strict CSP; CSV cells formula-escaped.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import ipaddress
import secrets
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..config import ConfigError, Settings
from ..db import Database
from ..utils import fmt_inr
from .queries import (
    DbResolver,
    get_closed_trades,
    get_daily_runs,
    get_open_lots,
    get_overview,
    normalize_mode,
    redact,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
SESSION_COOKIE = "etf_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
VALID_TABS = ("overview", "open-lots", "closed-trades", "daily-runs")
LOGIN_MAX_BODY = 4096
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60
MIN_PUBLIC_PASSWORD_LEN = 12
_CSV_TRIGGERS = ("=", "+", "-", "@", "\t", "\r", "\n")

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


# ---- helpers -----------------------------------------------------------------------------
def is_loopback(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def check_bind_allowed(cfg: Settings, host: str) -> None:
    """Fail closed: never serve without a password, and demand a strong one off-loopback."""
    if not cfg.ui_password:
        raise ConfigError("UI_PASSWORD must be set in .env to run the web dashboard")
    if not is_loopback(host) and len(cfg.ui_password) < MIN_PUBLIC_PASSWORD_LEN:
        raise ConfigError(
            f"UI_PASSWORD must be at least {MIN_PUBLIC_PASSWORD_LEN} characters when binding "
            f"to non-loopback host {host!r}"
        )


def _secure_eq(a: str, b: str) -> bool:
    # compare_digest on str raises TypeError for non-ASCII; compare UTF-8 bytes instead.
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _signing_key(password: str, secret: bytes) -> bytes:
    return hmac.new(secret, b"etf-shop-web-session-v2:" + password.encode("utf-8"),
                    hashlib.sha256).digest()


def _sign_session(key: bytes, ttl_seconds: int = SESSION_TTL_SECONDS,
                  now: float | None = None) -> str:
    exp = int(now if now is not None else time.time()) + ttl_seconds
    sig = hmac.new(key, f"etf:{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _verify_session(token: str | None, key: bytes, now: float | None = None) -> bool:
    if not token or "." not in token or len(token) > 200:
        return False
    exp_raw, sig = token.split(".", 1)
    if not exp_raw.isdigit():
        return False
    exp = int(exp_raw)
    t = int(now if now is not None else time.time())
    if exp < t or exp > t + SESSION_TTL_SECONDS:
        return False
    expected = hmac.new(key, f"etf:{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8"))


def csv_safe(value: Any) -> Any:
    """Neutralise spreadsheet formula injection (=, +, -, @ ...) in text cells."""
    if isinstance(value, str) and value.startswith(_CSV_TRIGGERS):
        return "'" + value
    return value


class LoginRateLimiter:
    """In-memory failed-login lockout per client key (behind a proxy this is global)."""

    def __init__(self, max_failures: int = LOGIN_MAX_FAILURES,
                 window_seconds: int = LOGIN_WINDOW_SECONDS):
        self.max_failures = max_failures
        self.window = window_seconds
        self._fails: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._fails.setdefault(key, deque())
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def blocked(self, key: str, now: float | None = None) -> bool:
        with self._lock:
            return len(self._prune(key, now if now is not None else time.time())) \
                >= self.max_failures

    def failure(self, key: str, now: float | None = None) -> None:
        with self._lock:
            self._prune(key, now if now is not None else time.time()).append(
                now if now is not None else time.time())
            if len(self._fails) > 10_000:  # bound memory under a spray of client keys
                self._fails = {k: v for k, v in self._fails.items() if v}

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


def _inr_filter(value: Any, sign: bool = False, decimals: int = 2) -> str:
    if value is None:
        return "—"
    return fmt_inr(float(value), decimals=decimals, sign=sign)


def _num_filter(value: Any, decimals: int = 2) -> str:
    if value is None:
        return "—"
    return f"{float(value):.{decimals}f}"


def chart_points(values: Iterable[float], width: int = 800, height: int = 200,
                 lo: float | None = None, hi: float | None = None) -> str:
    """SVG polyline points for a series (numbers only, so safe to emit in markup)."""
    vals = [float(v) for v in values]
    if not vals:
        return ""
    lo = min(vals) if lo is None else lo
    hi = max(vals) if hi is None else hi
    span = (hi - lo) or 1.0
    step = width / max(len(vals) - 1, 1)
    return " ".join(f"{i * step:.1f},{height - (v - lo) / span * height:.1f}"
                    for i, v in enumerate(vals))


# ---- app ---------------------------------------------------------------------------------
def create_app(
    cfg: Settings,
    *,
    paper_db: Database | None = None,
    live_db: Database | None = None,
    limiter: LoginRateLimiter | None = None,
) -> FastAPI:
    if not cfg.ui_password:
        raise ConfigError("UI_PASSWORD must be set in .env to run the web dashboard")

    resolver = DbResolver(cfg, paper_db=paper_db, live_db=live_db)
    # Without UI_SESSION_SECRET a random per-process key is used: a restart logs everyone out.
    secret = cfg.ui_session_secret.encode("utf-8") if cfg.ui_session_secret \
        else secrets.token_bytes(32)
    session_key = _signing_key(cfg.ui_password, secret)
    limiter = limiter or LoginRateLimiter()

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.autoescape = True  # explicit: every template is HTML-escaped
    templates.env.filters["inr"] = _inr_filter
    templates.env.filters["num"] = _num_filter
    templates.env.globals["chart_points"] = chart_points

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            resolver.close()

    app = FastAPI(title="ETF Shop Dashboard", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security",
                                        "max-age=31536000; includeSubDomains")
        return response

    def _cookie_secure(request: Request) -> bool:
        return cfg.ui_cookie_secure or request.url.scheme == "https"

    def _is_authed(request: Request) -> bool:
        return _verify_session(request.cookies.get(SESSION_COOKIE), session_key)

    def _auth_guard(request: Request, *, api: bool = False) -> Response | None:
        if _is_authed(request):
            return None
        if api:
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        if request.headers.get("hx-request") == "true":
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    def _ctx(request: Request, mode: str, **extra: Any) -> dict[str, Any]:
        return {
            "request": request,
            "mode": mode,
            "mode_lower": mode.lower(),
            "default_mode": cfg.mode,
            **extra,
        }

    def _render_tab(request: Request, tab: str, mode: str) -> tuple[str, dict[str, Any]]:
        db = resolver.get(mode)
        db_path = resolver.db_path(mode)
        if tab == "open-lots":
            return "partials/open_lots.html", _ctx(
                request, mode, data=get_open_lots(db, cfg, mode, db_path), tab=tab
            )
        if tab == "closed-trades":
            return "partials/closed_trades.html", _ctx(
                request, mode, data=get_closed_trades(db, mode, db_path, cfg), tab=tab
            )
        if tab == "daily-runs":
            return "partials/daily_runs.html", _ctx(
                request, mode, data=get_daily_runs(db, mode, db_path, cfg=cfg), tab=tab
            )
        return "partials/overview.html", _ctx(
            request, mode, data=get_overview(db, cfg, mode, db_path), tab="overview"
        )

    def _partial(request: Request, tab: str, mode: str | None) -> Response:
        guard = _auth_guard(request)
        if guard is not None:
            return guard
        tpl, ctx = _render_tab(request, tab, normalize_mode(mode, cfg.mode))
        return templates.TemplateResponse(request, tpl, ctx)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Response:
        if _is_authed(request):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request, "login.html", {"error": None})

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        client = request.client.host if request.client else "unknown"
        if limiter.blocked(client):
            return templates.TemplateResponse(
                request, "login.html",
                {"error": "Too many failed attempts. Try again later."}, status_code=429,
            )
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > LOGIN_MAX_BODY:
                return Response("Request too large", status_code=413)
        form = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        password = (form.get("password") or [""])[0]
        if not _secure_eq(password, cfg.ui_password):
            limiter.failure(client)
            return templates.TemplateResponse(
                request, "login.html", {"error": "Invalid password"}, status_code=401,
            )
        limiter.reset(client)
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(
            SESSION_COOKIE,
            _sign_session(session_key),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
            path="/",
        )
        return resp

    @app.post("/logout")
    def logout(request: Request) -> Response:
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="lax",
                           secure=_cookie_secure(request))
        return resp

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, mode: str | None = None, tab: str = "overview") -> Response:
        guard = _auth_guard(request)
        if guard is not None:
            return guard
        m = normalize_mode(mode, cfg.mode)
        active_tab = tab if tab in VALID_TABS else "overview"
        partial_tpl, ctx = _render_tab(request, active_tab, m)
        ctx["initial_partial"] = partial_tpl
        ctx["tabs"] = VALID_TABS
        return templates.TemplateResponse(request, "dashboard.html", ctx)

    @app.get("/partials/overview", response_class=HTMLResponse)
    def partial_overview(request: Request, mode: str | None = None) -> Response:
        return _partial(request, "overview", mode)

    @app.get("/partials/open-lots", response_class=HTMLResponse)
    def partial_open_lots(request: Request, mode: str | None = None) -> Response:
        return _partial(request, "open-lots", mode)

    @app.get("/partials/closed-trades", response_class=HTMLResponse)
    def partial_closed_trades(request: Request, mode: str | None = None) -> Response:
        return _partial(request, "closed-trades", mode)

    @app.get("/partials/daily-runs", response_class=HTMLResponse)
    def partial_daily_runs(request: Request, mode: str | None = None) -> Response:
        return _partial(request, "daily-runs", mode)

    @app.get("/api/equity-curve")
    def api_equity_curve(request: Request, mode: str | None = None) -> Response:
        guard = _auth_guard(request, api=True)
        if guard is not None:
            return guard
        m = normalize_mode(mode, cfg.mode)
        data = get_overview(resolver.get(m), cfg, m, resolver.db_path(m))
        return JSONResponse({"mode": m, **data["equity_chart"]})

    @app.get("/export/closed.csv")
    def export_closed_csv(request: Request, mode: str | None = None) -> Response:
        guard = _auth_guard(request)
        if guard is not None:
            return guard
        m = normalize_mode(mode, cfg.mode)
        data = get_closed_trades(resolver.get(m), m, resolver.db_path(m), cfg)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "id", "symbol", "status", "quantity", "buy_price", "buy_date",
            "target_price", "sell_price", "sell_date", "charges", "realized_pnl",
            "net_pnl", "return_pct", "net_return_pct", "hold_days", "buy_order_id", "gtt_id",
            "sell_order_id", "notes",
        ])
        for t in data["trades"]:
            writer.writerow([csv_safe(v) for v in (
                t["id"], t["symbol"], t["status"], t["quantity"], t["buy_price"],
                t["buy_date"], t["target_price"] if t["target_price"] is not None else "",
                t["sell_price"], t["sell_date"], t["charges"], t["realized_pnl"],
                t["net_pnl"], t["return_pct"], t["net_return_pct"],
                t["hold_days"] if t["hold_days"] is not None else "",
                t["buy_order_id"], t["gtt_id"], t["sell_order_id"], redact(t["notes"], cfg),
            )])
        filename = f"etf_shop_{m.lower()}_closed_trades.csv"  # m is PAPER/LIVE only
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return app
