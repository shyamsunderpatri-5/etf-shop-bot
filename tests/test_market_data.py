from unittest.mock import MagicMock

import pandas as pd
import pytest

from etf_bot.market_data import MarketDataError, MarketDataService


def _frame(data: dict[str, dict[str, list[float]]], index) -> pd.DataFrame:
    cols = {(t, f): v for t, fields in data.items() for f, v in fields.items()}
    return pd.DataFrame(cols, index=index)


DAILY = pd.date_range("2026-11-24", periods=3, freq="D", tz="Asia/Kolkata")
INTRA = pd.date_range("2026-11-30 14:40", periods=3, freq="min", tz="Asia/Kolkata")


class FakeYF:
    def __init__(self):
        self.daily = _frame({
            "ITBEES.NS": {"High": [40.0, 44.0, 41.0], "Close": [39.0, 40.0, 40.5]},
            "GOLDBEES.NS": {"High": [101, 102, 103], "Close": [100, 101, 102]},
        }, DAILY)
        self.intraday = _frame({
            "ITBEES.NS": {"High": [34.2, 34.5, 34.1], "Close": [34.1, 34.3, 34.0]},
            "GOLDBEES.NS": {"High": [99.0, 99.5, 99.2], "Close": [99.0, 99.1, 99.2]},
        }, INTRA)

    def download(self, tickers, period, interval, **kw):
        return self.daily if interval == "1d" else self.intraday


SYMS = ["ITBEES", "GOLDBEES"]


def test_close_basis_ignores_intraday_spikes():
    md = MarketDataService("yfinance", yf=FakeYF(), high_basis="close")
    snaps, warnings = md.get_snapshots(SYMS)
    by = {s.symbol: s for s in snaps}
    assert by["ITBEES"].high_52w == 40.5 and by["ITBEES"].ltp == 34.0
    assert by["GOLDBEES"].high_52w == 102 and by["GOLDBEES"].ltp_source == "yfinance"
    assert warnings == []


def test_high_basis_uses_daily_highs():
    md = MarketDataService("yfinance", yf=FakeYF(), high_basis="high")
    by = {s.symbol: s for s in md.get_snapshots(SYMS)[0]}
    assert by["ITBEES"].high_52w == 44.0


def test_auto_falls_back_to_yfinance_when_kite_quote_denied():
    kite = MagicMock()
    kite.quote.side_effect = PermissionError("Insufficient permission for that call")
    md = MarketDataService("auto", kite=kite, yf=FakeYF())
    snaps, warnings = md.get_snapshots(SYMS)
    assert {s.ltp_source for s in snaps} == {"yfinance"}
    assert any("Kite quote unavailable" in w for w in warnings)


def test_kite_quote_used_when_available():
    kite = MagicMock()
    kite.quote.return_value = {"NSE:ITBEES": {"last_price": 34.25, "ohlc": {"high": 34.6}},
                               "NSE:GOLDBEES": {"last_price": 99.3, "ohlc": {"high": 99.9}}}
    md = MarketDataService("kite", kite=kite, yf=FakeYF())
    by = {s.symbol: s for s in md.get_snapshots(SYMS)[0]}
    assert by["ITBEES"].ltp == 34.25 and by["ITBEES"].ltp_source == "kite"


def test_kite_only_mode_raises():
    kite = MagicMock()
    kite.quote.side_effect = PermissionError("denied")
    with pytest.raises(PermissionError):
        MarketDataService("kite", kite=kite, yf=FakeYF()).get_snapshots(SYMS)


def test_missing_symbol_is_warned_and_skipped():
    md = MarketDataService("yfinance", yf=FakeYF())
    snaps, warnings = md.get_snapshots(SYMS + ["NOSUCH"])
    assert len(snaps) == 2 and any("NOSUCH" in w for w in warnings)


def test_empty_download_raises(monkeypatch):
    yf = MagicMock()
    yf.download.return_value = pd.DataFrame()
    md = MarketDataService("yfinance", yf=yf)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(MarketDataError):
        md.get_snapshots(SYMS)
