"""Zero-touch Kite login: user id + password + TOTP → request_token → access_token.

The access token is cached in SQLite for the current IST date and checked with ``profile()``
before it is reused.
"""
from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import requests

from .utils import today_ist

log = logging.getLogger(__name__)

KITE_ROOT = "https://kite.zerodha.com"
CONNECT_URL = KITE_ROOT + "/connect/login?v=3&api_key={api_key}"
LOGIN_URL = KITE_ROOT + "/api/login"
TWOFA_URL = KITE_ROOT + "/api/twofa"
TOKEN_KV_KEY = "kite_access_token"
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"


class LoginError(RuntimeError):
    pass


def extract_request_token(url: str | None) -> str | None:
    if not url:
        return None
    qs = parse_qs(urlparse(url).query)
    vals = qs.get("request_token")
    return vals[0] if vals else None


def _totp_now(secret: str, min_remaining: float = 3.0) -> str:
    import pyotp  # noqa: PLC0415

    totp = pyotp.TOTP(secret)
    remaining = totp.interval - (time.time() % totp.interval)
    if remaining < min_remaining:  # avoid sending a code that expires in flight
        time.sleep(remaining + 0.5)
    return totp.now()


def _json(resp: requests.Response, step: str) -> dict:
    try:
        data = resp.json()
    except ValueError as exc:
        raise LoginError(f"{step}: non-JSON response (HTTP {resp.status_code})") from exc
    if resp.status_code != 200 or data.get("status") != "success":
        raise LoginError(f"{step} failed: {data.get('message') or resp.status_code}")
    return data


def follow_for_request_token(session: requests.Session, url: str, max_hops: int = 10,
                             timeout: float = 20) -> str:
    """Follow redirects by hand; the final hop targets the app's redirect URL (which may not
    even be reachable), so the token is read from the Location header."""
    for _ in range(max_hops):
        token = extract_request_token(url)
        if token:
            return token
        resp = session.get(url, allow_redirects=False, timeout=timeout)
        loc = resp.headers.get("Location")
        if not loc:
            break
        url = urljoin(url, loc)
    token = extract_request_token(url)
    if not token:
        raise LoginError("request_token not found in redirect chain. Check the app's redirect URL "
                         "and that the Kite app is authorised for this user.")
    return token


def generate_request_token(api_key: str, user_id: str, password: str, totp_secret: str,
                           proxies: dict | None = None, session: requests.Session | None = None,
                           timeout: float = 20) -> str:
    s = session or requests.Session()
    s.headers.update({"User-Agent": _UA, "X-Kite-Version": "3"})
    if proxies:
        s.proxies.update(proxies)

    r = s.get(CONNECT_URL.format(api_key=api_key), timeout=timeout)
    connect_url = r.url  # now carries sess_id
    login = _json(s.post(LOGIN_URL, data={"user_id": user_id, "password": password},
                         timeout=timeout), "password login")
    request_id = login["data"]["request_id"]

    last_err: Exception | None = None
    for attempt in range(2):  # one retry for a TOTP that rolled over in flight
        try:
            _json(s.post(TWOFA_URL, data={
                "user_id": user_id, "request_id": request_id,
                "twofa_value": _totp_now(totp_secret), "twofa_type": "totp", "skip_totp": "true",
            }, timeout=timeout), "TOTP 2FA")
            break
        except LoginError as exc:
            last_err = exc
            log.warning("TOTP attempt %d failed: %s", attempt + 1, exc)
            time.sleep(31 - (time.time() % 30))
    else:
        raise LoginError(str(last_err))

    sep = "&" if "?" in connect_url else "?"
    return follow_for_request_token(s, connect_url + sep + "skip_session=true", timeout=timeout)


def get_kite(cfg, db, force_login: bool = False) -> Any:
    """Return an authenticated ``KiteConnect`` client, logging in only when needed."""
    from kiteconnect import KiteConnect  # noqa: PLC0415
    from kiteconnect import exceptions as kex  # noqa: PLC0415

    if not cfg.has_kite_credentials:
        raise LoginError("Kite credentials missing in .env")
    kite = KiteConnect(api_key=cfg.kite_api_key, proxies=cfg.proxies, timeout=20)
    today = today_ist().isoformat()

    cached = db.kv_get(TOKEN_KV_KEY)
    if not force_login and cached and cached.get("date") == today and cached.get("token"):
        kite.set_access_token(cached["token"])
        try:
            kite.profile()
            log.info("Reusing cached Kite access token for %s", today)
            return kite
        except kex.TokenException:
            log.info("Cached access token rejected; logging in again")

    log.info("Performing TOTP login for %s", cfg.kite_user_id)
    request_token = generate_request_token(cfg.kite_api_key, cfg.kite_user_id, cfg.kite_password,
                                           cfg.kite_totp_secret, proxies=cfg.proxies)
    session = kite.generate_session(request_token, api_secret=cfg.kite_api_secret)
    kite.set_access_token(session["access_token"])
    db.kv_set(TOKEN_KV_KEY, {"date": today, "token": session["access_token"]})
    log.info("Kite login OK (user %s)", session.get("user_id"))
    return kite
