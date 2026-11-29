"""Market data: 52-week highs from yfinance, LTP from Kite quote (with yfinance fallback)."""
from __future__ import annotations

import logging
import math
from typing import Any, Sequence

from .constants import EXCHANGE, YF_SUFFIX
from .ranking import ETFSnapshot
from .utils import retry

log = logging.getLogger(__name__)


class MarketDataError(RuntimeError):
    pass


def _series(df: Any, ticker: str, field: str):
    """Extract one column for one ticker from a yfinance frame (single or multi-index)."""
    if df is None or getattr(df, "empty", True):
        return None
    cols = df.columns
    try:
        if getattr(cols, "nlevels", 1) > 1:
            lvl0 = set(cols.get_level_values(0))
            if ticker in lvl0:
                return df[ticker][field].dropna()
            if field in lvl0:
                return df[field][ticker].dropna()
            return None
        return df[field].dropna()
    except KeyError:
        return None


def _finite(x: Any) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    # yfinance returns float32-derived values (103.69999694824219); round to the paisa
    return round(f, 4) if math.isfinite(f) and f > 0 else None


class MarketDataService:
    """Builds :class:`ETFSnapshot` objects for the watchlist."""

    def __init__(self, ltp_source: str = "auto", kite: Any = None, yf: Any = None,
                 high_basis: str = "close", exchange: str = EXCHANGE, suffix: str = YF_SUFFIX):
        if yf is None:
            import yfinance as yf  # noqa: PLC0415 – heavy import, only when needed
        self.yf = yf
        self.kite = kite
        self.ltp_source = ltp_source if kite is not None else "yfinance"
        self.high_field = "High" if high_basis == "high" else "Close"
        self.exchange = exchange
        self.suffix = suffix

    def _ticker(self, symbol: str) -> str:
        return f"{symbol}{self.suffix}"

    # ---- 52-week highs ----------------------------------------------------------------
    @retry(times=3, delay=3)
    def _download(self, tickers: list[str], **kwargs):
        df = self.yf.download(tickers, group_by="ticker", auto_adjust=False, progress=False,
                              threads=True, **kwargs)
        if df is None or df.empty:
            raise MarketDataError(f"yfinance returned no data for {kwargs}")
        return df

    def fetch_52w_highs(self, symbols: Sequence[str]) -> dict[str, float]:
        tickers = [self._ticker(s) for s in symbols]
        df = self._download(tickers, period="1y", interval="1d")
        highs: dict[str, float] = {}
        for s, t in zip(symbols, tickers):
            col = _series(df, t, self.high_field)
            if col is not None and len(col):
                v = _finite(col.max())
                if v:
                    highs[s] = v
        if not highs:
            raise MarketDataError("No 52-week highs could be computed from yfinance data")
        return highs

    # ---- LTP ------------------------------------------------------------------------------
    def _kite_ltps(self, symbols: Sequence[str]) -> tuple[dict[str, float], dict[str, float]]:
        keys = [f"{self.exchange}:{s}" for s in symbols]
        quotes = self.kite.quote(keys) or {}
        ltps, day_highs = {}, {}
        for s, k in zip(symbols, keys):
            q = quotes.get(k) or {}
            ltp = _finite(q.get("last_price"))
            if ltp:
                ltps[s] = ltp
            dh = _finite((q.get("ohlc") or {}).get("high"))
            if dh:
                day_highs[s] = dh
        if not ltps:
            raise MarketDataError("Kite quote returned no prices")
        return ltps, day_highs

    def _yf_ltps(self, symbols: Sequence[str]) -> tuple[dict[str, float], dict[str, float]]:
        tickers = [self._ticker(s) for s in symbols]
        df = self._download(tickers, period="5d", interval="1m")
        ltps, day_highs = {}, {}
        for s, t in zip(symbols, tickers):
            close = _series(df, t, "Close")
            if close is None or not len(close):
                continue
            ltp = _finite(close.iloc[-1])
            if ltp:
                ltps[s] = ltp
            high = _series(df, t, "High")
            if high is not None and len(high):
                last_day = high.index[-1].date()
                today = high[[ts.date() == last_day for ts in high.index]]
                dh = _finite(today.max())
                if dh:
                    day_highs[s] = dh
        if not ltps:
            raise MarketDataError("yfinance returned no intraday prices")
        return ltps, day_highs

    def fetch_ltps(self, symbols: Sequence[str]) -> tuple[dict[str, float], dict[str, float], str, list[str]]:
        warnings: list[str] = []
        if self.ltp_source in ("auto", "kite"):
            try:
                ltps, highs = self._kite_ltps(symbols)
                return ltps, highs, "kite", warnings
            except Exception as exc:
                if self.ltp_source == "kite":
                    raise
                msg = (f"Kite quote unavailable ({type(exc).__name__}: {exc}); "
                       "using yfinance LTP (may be delayed)")
                log.warning(msg)
                warnings.append(msg)
        ltps, highs = self._yf_ltps(symbols)
        return ltps, highs, "yfinance", warnings

    # ---- snapshots ---------------------------------------------------------------------
    def get_snapshots(self, symbols: Sequence[str]) -> tuple[list[ETFSnapshot], list[str]]:
        highs = self.fetch_52w_highs(symbols)
        ltps, day_highs, source, warnings = self.fetch_ltps(symbols)
        snaps: list[ETFSnapshot] = []
        for s in symbols:
            ltp, high = ltps.get(s), highs.get(s)
            if not ltp or not high:
                warnings.append(f"{s}: missing data (LTP={ltp}, 52W high={high}); skipped")
                continue
            today_high = day_highs.get(s, 0.0) if self.high_field == "High" else 0.0
            snaps.append(ETFSnapshot(s, ltp, max(high, today_high, ltp), source))
        return snaps, warnings
