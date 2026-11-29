from datetime import date
from unittest.mock import MagicMock

import pytest

from etf_bot.auth import LoginError, extract_request_token, follow_for_request_token
from etf_bot.config import ConfigError, Settings
from etf_bot.notifier import TELEGRAM_LIMIT, TelegramNotifier, build_summary
from etf_bot.reconcile import ExitFill, ReconcileReport
from etf_bot.runner import RunOutcome
from etf_bot.strategy import BUY, Decision

from .conftest import ranked


# ---- auth ---------------------------------------------------------------------------------
def _resp(location=None):
    r = MagicMock()
    r.headers = {"Location": location} if location else {}
    return r


def test_extract_request_token():
    assert extract_request_token("http://127.0.0.1/?action=login&request_token=abc123&status=success") == "abc123"
    assert extract_request_token("https://kite.zerodha.com/connect/login?sess_id=1") is None
    assert extract_request_token(None) is None


def test_follow_redirect_chain_reads_token_from_location():
    s = MagicMock()
    s.get.side_effect = [
        _resp("/connect/finish?sess_id=1"),
        _resp("http://127.0.0.1:9/cb?request_token=tok42&action=login&status=success"),
    ]
    assert follow_for_request_token(s, "https://kite.zerodha.com/connect/login?v=3&api_key=k") == "tok42"
    assert s.get.call_count == 2
    assert s.get.call_args_list[1].args[0] == "https://kite.zerodha.com/connect/finish?sess_id=1"


def test_follow_redirect_chain_without_token_raises():
    s = MagicMock()
    s.get.return_value = _resp(None)
    with pytest.raises(LoginError):
        follow_for_request_token(s, "https://kite.zerodha.com/connect/login?v=3")


# ---- config -------------------------------------------------------------------------------
def test_config_defaults_and_paper_db():
    c = Settings.from_env({}).validate()
    assert c.dry_run and c.total_capital == 100_000 and c.total_slots == 40
    assert c.max_slots_per_etf == 6 and str(c.db_path).endswith("etf_shop_paper.db")
    assert len(c.watchlist) == 10 and c.proxies is None


def test_config_parsing():
    c = Settings.from_env({"DRY_RUN": "false", "TOTAL_CAPITAL": "2,00,000", "KITE_API_KEY": "k",
                           "KITE_API_SECRET": "s", "KITE_USER_ID": "AB1234", "KITE_PASSWORD": "p",
                           "KITE_TOTP_SECRET": "ABCD EFGH", "WATCHLIST": "itbees, goldbees",
                           "HTTPS_PROXY": "http://proxy:3128"}).validate()
    assert not c.dry_run and c.total_capital == 200_000
    assert c.watchlist == ("ITBEES", "GOLDBEES")
    assert c.kite_totp_secret == "ABCDEFGH"
    assert c.proxies == {"https": "http://proxy:3128", "http": "http://proxy:3128"}
    assert str(c.db_path).endswith("etf_shop.db")


def test_live_requires_credentials():
    with pytest.raises(ConfigError, match="Live mode"):
        Settings.from_env({"DRY_RUN": "false"}).validate()


@pytest.mark.parametrize("env", [{"DRY_RUN": "maybe"}, {"TOTAL_SLOTS": "abc"},
                                 {"MAX_SLOTS_PER_ETF": "0"}, {"LTP_SOURCE": "nse"}])
def test_invalid_config(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env).validate()


# ---- notifier -----------------------------------------------------------------------------
def _outcome():
    o = RunOutcome(run_date=date(2026, 11, 30), mode="PAPER", slots_used=12, total_slots=40,
                   slot_amount=2512.3, realized_pnl=4321.5, held_counts={"PHARMABEES": 2})
    o.ranked = ranked(("PHARMABEES", 21.3, 12.35), ("ITBEES", 34.0, 10.0), ("A", 1, 5),
                      ("B", 1, 4), ("C", 1, 3), ("D", 1, 2))
    o.decision = Decision(action=BUY, reason="P1", symbol="ITBEES", priority=1, quantity=73,
                          limit_price=34.05, ltp=34.0)
    o.order_id = "2511300001"
    o.report = ReconcileReport(exit_orders=["GTT SELL 73 ITBEES @ ₹36.10 (id 9)"],
                               exits=[ExitFill(1, "GOLDBEES", 25, 100.0, 106.0, 150.0)],
                               warnings=["x < y & z"])
    return o


def test_summary_contents():
    msg = build_summary(_outcome())
    assert "Top 5" in msg and "PHARMABEES" in msg and "\nD " not in msg  # only 5 rows
    assert "BUY 73 × ITBEES @ ₹34.05" in msg and "2511300001" in msg
    assert "GTT SELL 73 ITBEES" in msg
    assert "Slots <b>12/40</b>" in msg
    assert "+₹4,321.50" in msg and "+₹150.00" in msg
    assert "x &lt; y &amp; z" in msg  # HTML escaped


def test_summary_truncated():
    o = _outcome()
    o.warnings = ["w" * 500] * 20
    assert len(build_summary(o)) <= TELEGRAM_LIMIT


def test_telegram_send_and_disabled():
    session = MagicMock()
    session.post.return_value.status_code = 200
    n = TelegramNotifier("tok", "chat", session=session)
    assert n.send("<b>hi</b>") is True
    kw = session.post.call_args.kwargs["json"]
    assert kw["chat_id"] == "chat" and kw["parse_mode"] == "HTML"
    assert TelegramNotifier("", "").send("x") is False
