"""Typed settings loaded from environment / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from .constants import DEFAULT_WATCHLIST


class ConfigError(ValueError):
    """Invalid or missing configuration."""


_TRUE = {"1", "true", "yes", "y", "on"}
_FALSE = {"0", "false", "no", "n", "off", ""}


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    v = raw.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ConfigError(f"{key} must be a boolean, got {raw!r}")


def _num(env: Mapping[str, str], key: str, default, cast):
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return cast(raw.strip().replace("_", "").replace(",", ""))
    except ValueError as exc:
        raise ConfigError(f"{key} must be a {cast.__name__}, got {raw!r}") from exc


def _str(env: Mapping[str, str], key: str, default: str = "") -> str:
    return (env.get(key) or default).strip()


@dataclass(frozen=True)
class Settings:
    dry_run: bool = True

    kite_api_key: str = ""
    # Secrets are excluded from repr() so a logged/printed Settings never leaks them.
    kite_api_secret: str = field(default="", repr=False)
    kite_user_id: str = ""
    kite_password: str = field(default="", repr=False)
    kite_totp_secret: str = field(default="", repr=False)

    total_capital: float = 100_000.0
    total_slots: int = 40
    max_slots_per_etf: int = 6
    averaging_gap_pct: float = 3.0
    target_profit_pct: float = 6.0
    buy_limit_buffer_pct: float = 0.1
    tick_size: float = 0.05
    top_n_candidates: int = 3
    compound_profits: bool = True
    watchlist: tuple[str, ...] = DEFAULT_WATCHLIST

    ltp_source: str = "auto"  # auto | kite | yfinance
    high_52w_basis: str = "close"  # close (robust to bad ticks) | high
    order_fill_timeout_sec: int = 90

    db_path: Path = Path("data/etf_shop_paper.db")
    log_dir: Path = Path("logs")
    holidays_file: Path | None = None

    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    https_proxy: str = field(default="", repr=False)  # may embed proxy credentials

    # ---- web dashboard -------------------------------------------------------------
    ui_password: str = field(default="", repr=False)
    ui_session_secret: str = field(default="", repr=False)  # empty = random per process
    ui_cookie_secure: bool = False  # force Secure cookie (auto-on when request is https)
    web_host: str = "127.0.0.1"
    web_port: int = 8080

    # ---- derived -----------------------------------------------------------------------
    @property
    def proxies(self) -> dict[str, str] | None:
        if not self.https_proxy:
            return None
        return {"https": self.https_proxy, "http": self.https_proxy}

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def has_kite_credentials(self) -> bool:
        return all([self.kite_api_key, self.kite_api_secret, self.kite_user_id,
                    self.kite_password, self.kite_totp_secret])

    @property
    def mode(self) -> str:
        return "PAPER" if self.dry_run else "LIVE"

    def db_path_for(self, paper: bool) -> Path:
        """Resolve the paper or live SQLite path relative to the configured ``db_path``."""
        if paper == self.dry_run:
            return self.db_path
        p = self.db_path
        if paper:
            return p if p.stem.endswith("_paper") else p.with_name(f"{p.stem}_paper{p.suffix}")
        if p.stem.endswith("_paper"):
            return p.with_name(f"{p.stem[:-6]}{p.suffix}")
        return p.with_name("etf_shop.db")

    # ---- construction ------------------------------------------------------------------
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        dry_run = _bool(env, "DRY_RUN", True)
        wl_raw = _str(env, "WATCHLIST")
        watchlist = (tuple(s.strip().upper() for s in wl_raw.split(",") if s.strip())
                     if wl_raw else DEFAULT_WATCHLIST)
        default_db = "data/etf_shop_paper.db" if dry_run else "data/etf_shop.db"
        holidays = _str(env, "NSE_HOLIDAYS_FILE")
        return cls(
            dry_run=dry_run,
            kite_api_key=_str(env, "KITE_API_KEY"),
            kite_api_secret=_str(env, "KITE_API_SECRET"),
            kite_user_id=_str(env, "KITE_USER_ID"),
            kite_password=env.get("KITE_PASSWORD", ""),  # do not strip passwords
            kite_totp_secret=_str(env, "KITE_TOTP_SECRET").replace(" ", ""),
            total_capital=_num(env, "TOTAL_CAPITAL", 100_000.0, float),
            total_slots=_num(env, "TOTAL_SLOTS", 40, int),
            max_slots_per_etf=_num(env, "MAX_SLOTS_PER_ETF", 6, int),
            averaging_gap_pct=_num(env, "AVERAGING_GAP_PCT", 3.0, float),
            target_profit_pct=_num(env, "TARGET_PROFIT_PCT", 6.0, float),
            buy_limit_buffer_pct=_num(env, "BUY_LIMIT_BUFFER_PCT", 0.1, float),
            tick_size=_num(env, "TICK_SIZE", 0.05, float),
            top_n_candidates=_num(env, "TOP_N_CANDIDATES", 3, int),
            compound_profits=_bool(env, "COMPOUND_PROFITS", True),
            watchlist=watchlist,
            ltp_source=_str(env, "LTP_SOURCE", "auto").lower(),
            high_52w_basis=_str(env, "HIGH_52W_BASIS", "close").lower(),
            order_fill_timeout_sec=_num(env, "ORDER_FILL_TIMEOUT_SEC", 90, int),
            db_path=Path(_str(env, "DB_PATH", default_db)),
            log_dir=Path(_str(env, "LOG_DIR", "logs")),
            holidays_file=Path(holidays) if holidays else None,
            telegram_bot_token=_str(env, "TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_str(env, "TELEGRAM_CHAT_ID"),
            https_proxy=_str(env, "HTTPS_PROXY") or _str(env, "https_proxy"),
            ui_password=env.get("UI_PASSWORD", ""),  # do not strip passwords
            ui_session_secret=env.get("UI_SESSION_SECRET", ""),
            ui_cookie_secure=_bool(env, "UI_COOKIE_SECURE", False),
            web_host=_str(env, "WEB_HOST", "127.0.0.1"),
            web_port=_num(env, "WEB_PORT", 8080, int),
        )

    def validate(self) -> "Settings":
        errs: list[str] = []
        if self.total_capital <= 0:
            errs.append("TOTAL_CAPITAL must be > 0")
        if self.total_slots < 1:
            errs.append("TOTAL_SLOTS must be >= 1")
        if not 1 <= self.max_slots_per_etf <= self.total_slots:
            errs.append("MAX_SLOTS_PER_ETF must be between 1 and TOTAL_SLOTS")
        if self.averaging_gap_pct < 0:
            errs.append("AVERAGING_GAP_PCT must be >= 0")
        if self.target_profit_pct <= 0:
            errs.append("TARGET_PROFIT_PCT must be > 0")
        if not 0 <= self.buy_limit_buffer_pct <= 2:
            errs.append("BUY_LIMIT_BUFFER_PCT must be between 0 and 2")
        if self.tick_size <= 0:
            errs.append("TICK_SIZE must be > 0")
        if self.top_n_candidates < 1:
            errs.append("TOP_N_CANDIDATES must be >= 1")
        if not self.watchlist:
            errs.append("WATCHLIST is empty")
        if self.ltp_source not in {"auto", "kite", "yfinance"}:
            errs.append("LTP_SOURCE must be auto, kite or yfinance")
        if self.high_52w_basis not in {"high", "close"}:
            errs.append("HIGH_52W_BASIS must be high or close")
        if not 1 <= self.web_port <= 65535:
            errs.append("WEB_PORT must be between 1 and 65535")
        if self.order_fill_timeout_sec < 0:
            errs.append("ORDER_FILL_TIMEOUT_SEC must be >= 0")
        if not self.dry_run and not self.has_kite_credentials:
            errs.append("Live mode (DRY_RUN=false) needs KITE_API_KEY, KITE_API_SECRET, "
                        "KITE_USER_ID, KITE_PASSWORD and KITE_TOTP_SECRET")
        if not self.dry_run and self.ltp_source == "yfinance":
            errs.append("LTP_SOURCE=yfinance is only allowed in DRY_RUN; use auto or kite live")
        if errs:
            raise ConfigError("; ".join(errs))
        return self
