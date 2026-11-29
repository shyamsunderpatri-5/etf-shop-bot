from datetime import date, datetime

from etf_bot.constants import IST
from etf_bot.market_calendar import is_market_hours, is_order_window, is_trading_day, load_holidays


def test_weekend():
    ok, reason = is_trading_day(date(2026, 11, 28))  # Saturday
    assert not ok and "weekend" in reason
    assert not is_trading_day(date(2026, 11, 29))[0]  # Sunday


def test_holiday():
    ok, reason = is_trading_day(date(2026, 12, 25))
    assert not ok and "holiday" in reason


def test_regular_weekday():
    assert is_trading_day(date(2026, 11, 30))[0]


def test_extra_holiday_file(tmp_path):
    f = tmp_path / "hol.txt"
    f.write_text("# custom\n2026-11-30  # special closure\n\n", encoding="utf-8")
    hol = load_holidays(f)
    assert not is_trading_day(date(2026, 11, 30), hol)[0]


def test_missing_holiday_file_is_tolerated(tmp_path):
    assert date(2026, 12, 25) in load_holidays(tmp_path / "nope.txt")


def test_market_hours():
    d = dict(year=2026, month=11, day=30, tzinfo=IST)
    assert is_order_window(datetime(hour=14, minute=45, **d))
    assert not is_order_window(datetime(hour=15, minute=26, **d))
    assert is_market_hours(datetime(hour=15, minute=29, **d))
    assert not is_market_hours(datetime(hour=9, minute=0, **d))
