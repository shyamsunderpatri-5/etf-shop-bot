import pytest

from etf_bot.utils import buy_limit_price, fmt_inr, order_tag, pct_fall, retry, round_to_tick, target_price


class TestRoundToTick:
    @pytest.mark.parametrize("price,expected", [
        (100.0, 100.0),
        (100.02, 100.0),
        (100.025, 100.05),   # half rounds up
        (100.03, 100.05),
        (100.074, 100.05),
        (100.076, 100.10),
        (0.01, 0.05),        # never rounds to zero
    ])
    def test_nearest(self, price, expected):
        assert round_to_tick(price, 0.05, "nearest") == pytest.approx(expected)

    @pytest.mark.parametrize("price,expected", [
        (100.0, 100.0),
        (100.0001, 100.05),
        (100.04, 100.05),
        (107.4522, 107.50),
    ])
    def test_up(self, price, expected):
        assert round_to_tick(price, 0.05, "up") == pytest.approx(expected)

    @pytest.mark.parametrize("price,expected", [(100.049, 100.0), (100.05, 100.05), (9.99, 9.95)])
    def test_down(self, price, expected):
        assert round_to_tick(price, 0.05, "down") == pytest.approx(expected)

    def test_float_noise_does_not_bump_up(self):
        # 21.367924528301884 * 1.06 == 22.650000000000002 in binary floating point
        noisy = 22.650000000000002
        assert round_to_tick(noisy, 0.05, "up") == 22.65

    def test_result_is_exact_multiple_of_tick(self):
        for p in (21.3333, 99.987, 1234.5678, 7.01):
            r = round_to_tick(p, 0.05, "nearest")
            assert abs(round(r / 0.05) * 0.05 - r) < 1e-9

    def test_other_tick_sizes(self):
        assert round_to_tick(100.123, 0.01, "nearest") == pytest.approx(100.12)
        assert round_to_tick(100.123, 0.10, "up") == pytest.approx(100.2)

    @pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), None])
    def test_invalid_price(self, bad):
        with pytest.raises(ValueError):
            round_to_tick(bad, 0.05)

    def test_invalid_args(self):
        with pytest.raises(ValueError):
            round_to_tick(100, 0)
        with pytest.raises(ValueError):
            round_to_tick(100, 0.05, "sideways")


class TestPriceHelpers:
    def test_buy_limit_price_buffer_and_tick(self):
        # 250 * 1.001 = 250.25 → already on tick
        assert buy_limit_price(250.0, 0.1, 0.05) == pytest.approx(250.25)
        # 21.30 * 1.001 = 21.3213 → up to 21.35
        assert buy_limit_price(21.30, 0.1, 0.05) == pytest.approx(21.35)

    def test_buy_limit_never_below_ltp(self):
        for ltp in (9.0, 9.01, 21.3, 99.99, 280.15, 555.55):
            assert buy_limit_price(ltp, 0.1, 0.05) >= ltp * 1.001 - 1e-9

    def test_target_price_is_at_least_six_percent(self):
        assert target_price(100.0, 6.0, 0.05) == pytest.approx(106.0)
        assert target_price(101.37, 6.0, 0.05) == pytest.approx(107.50)
        for buy in (9.05, 21.35, 33.33, 271.4, 702.15):
            t = target_price(buy, 6.0, 0.05)
            assert t >= buy * 1.06 - 1e-9
            assert t - buy * 1.06 < 0.05 + 1e-9

    def test_pct_fall(self):
        assert pct_fall(100, 80) == pytest.approx(20.0)
        assert pct_fall(100, 120) == 0.0
        with pytest.raises(ValueError):
            pct_fall(0, 10)


def test_fmt_inr():
    assert fmt_inr(100000) == "₹1,00,000.00"
    assert fmt_inr(2500) == "₹2,500.00"
    assert fmt_inr(12345678.9) == "₹1,23,45,678.90"
    assert fmt_inr(-152.1) == "-₹152.10"
    assert fmt_inr(152.1, sign=True) == "+₹152.10"
    assert fmt_inr(999) == "₹999.00"


def test_order_tag_fits_kite_limit():
    from datetime import date

    tag = order_tag(date(2026, 11, 30))
    assert tag == "ETFSHOP20261130"
    assert len(tag) <= 20


def test_retry_retries_then_succeeds():
    calls = {"n": 0}

    @retry(times=3, delay=0, sleep=lambda s: None, exceptions=(ConnectionError,))
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("boom")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3


def test_retry_gives_up():
    @retry(times=2, delay=0, sleep=lambda s: None, exceptions=(ConnectionError,))
    def always():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        always()
