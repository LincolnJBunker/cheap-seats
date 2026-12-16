from __future__ import annotations

from datetime import date

import pytest

from flighttracker.analysis.deals import (
    BaselineSource,
    Market,
    Tier,
    Trip,
    describe_dates,
    judge,
)

TRIP = Trip("SLC", "ZRH", date(2027, 5, 10), date(2027, 5, 20))
GOOGLE = Market(google_low_cents=98_000, google_high_cents=135_000)


def tier(price_cents: int, market: Market) -> Tier | None:
    verdict = judge(TRIP, price_cents, market)
    return verdict.tier if verdict else None


class TestTiers:
    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (90_001, None),
            (90_000, Tier.GOOD),  # exactly 10% below
            (75_001, Tier.GOOD),
            (75_000, Tier.GREAT),  # exactly 25%
            (55_001, Tier.GREAT),
            (55_000, Tier.MISTAKE),  # exactly 45%
        ],
    )
    def test_google_thresholds(self, price: int, expected: Tier | None) -> None:
        assert tier(price, Market(google_low_cents=100_000)) == expected

    @pytest.mark.parametrize(
        ("price", "expected"),
        [(80_001, None), (80_000, Tier.GOOD), (65_000, Tier.GREAT), (45_000, Tier.MISTAKE)],
    )
    def test_own_history_thresholds(self, price: int, expected: Tier | None) -> None:
        assert tier(price, Market(own_n=20, own_median_cents=100_000)) == expected

    def test_own_history_needs_enough_observations(self) -> None:
        thin = Market(own_n=19, own_median_cents=500_000, google_low_cents=100_000)
        verdict = judge(TRIP, 90_000, thin)
        assert verdict and verdict.baseline_source is BaselineSource.GOOGLE_TYPICAL

    def test_no_baseline_means_no_deal(self) -> None:
        assert judge(TRIP, 1_000, Market()) is None

    def test_wide_google_range_does_not_turn_normal_fares_into_mistakes(self) -> None:
        """Geneva, Dec 2026: $1,162 against $1,150-$4,400. The midpoint called this 58% off."""
        geneva = Market(google_low_cents=115_000, google_high_cents=440_000)
        assert tier(116_200, geneva) is None

    def test_steady_prices_do_not_turn_a_small_dip_into_a_mistake(self) -> None:
        steady = Market(own_n=30, own_median_cents=137_300, own_stddev_cents=3_000)
        assert tier(120_000, steady) is None  # 5.8 standard deviations, but only 13% off


def test_explanation_uses_google_range() -> None:
    verdict = judge(TRIP, 66_000, GOOGLE)
    assert verdict and verdict.tier is Tier.GREAT
    assert verdict.explanation == (
        "$660 round trip SLC to ZRH, May 10 to 20, 2027: 32% below the low end of Google's "
        "typical range ($980 to $1,350)."
    )


def test_explanation_uses_own_history() -> None:
    market = Market(42, 100_000, 10_000, 98_000, 135_000)
    verdict = judge(TRIP, 60_000, market)
    assert verdict and verdict.z_score == -4.0 and verdict.baseline_n == 42
    assert "40% below our 120-day median of $1,000 for that month (42 price points)" in (
        verdict.explanation
    )


@pytest.mark.parametrize(
    ("depart", "ret", "expected"),
    [
        (date(2027, 5, 10), date(2027, 5, 20), "May 10 to 20, 2027"),
        (date(2027, 5, 28), date(2027, 6, 7), "May 28 to Jun 7, 2027"),
        (date(2027, 12, 28), date(2028, 1, 7), "Dec 28, 2027 to Jan 7, 2028"),
        (date(2027, 5, 10), None, "May 10, 2027"),
    ],
)
def test_describe_dates(depart: date, ret: date | None, expected: str) -> None:
    assert describe_dates(depart, ret) == expected
