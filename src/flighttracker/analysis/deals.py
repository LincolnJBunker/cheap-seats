"""Deal rules, version v1. Pure functions: no I/O, no clock.

Every threshold is documented, with the data behind it, in docs/deal-rules.md. Changing a rule means
bumping RULE_VERSION, so old deals stay explainable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

RULE_VERSION = "v1"

# Below this many de-duplicated observations, our own median isn't trusted.
MIN_OWN_HISTORY = 20

# Itineraries outside these limits are never considered, however cheap.
MAX_STOPS = 2
MAX_DURATION_RATIO = 2.5  # x the route's median duration


class Tier(StrEnum):
    GOOD = "good"
    GREAT = "great"
    MISTAKE = "mistake"


class BaselineSource(StrEnum):
    OWN_HISTORY = "own_history"
    GOOGLE_TYPICAL = "google_typical"


# Percent below the baseline, strongest tier first. The bars differ because the baselines do: our
# own baseline is a median, Google's is already the cheap end of its typical range.
THRESHOLDS: dict[BaselineSource, tuple[tuple[Tier, int], ...]] = {
    BaselineSource.OWN_HISTORY: ((Tier.MISTAKE, 55), (Tier.GREAT, 35), (Tier.GOOD, 20)),
    BaselineSource.GOOGLE_TYPICAL: ((Tier.MISTAKE, 45), (Tier.GREAT, 25), (Tier.GOOD, 10)),
}


@dataclass(frozen=True)
class Market:
    """What we know about normal prices for a search."""

    own_n: int = 0
    own_median_cents: int | None = None
    own_stddev_cents: int | None = None
    google_low_cents: int | None = None
    google_high_cents: int | None = None


@dataclass(frozen=True)
class Trip:
    origin: str
    destination: str
    depart_date: date
    return_date: date | None


@dataclass(frozen=True)
class Verdict:
    tier: Tier
    baseline_source: BaselineSource
    baseline_cents: int
    baseline_n: int | None
    pct_below: float
    z_score: float | None
    explanation: str


def dollars(cents: int) -> str:
    return f"${cents / 100:,.0f}"


def describe_dates(depart: date, ret: date | None) -> str:
    start = f"{depart:%b} {depart.day}"
    if ret is None:
        return f"{start}, {depart.year}"
    if ret.year != depart.year:
        return f"{start}, {depart.year} to {ret:%b} {ret.day}, {ret.year}"
    end = str(ret.day) if ret.month == depart.month else f"{ret:%b} {ret.day}"
    return f"{start} to {end}, {ret.year}"


def judge(trip: Trip, price_cents: int, market: Market) -> Verdict | None:
    """Classify a price, or return None when it isn't a deal (or there's nothing to compare to)."""
    z_score: float | None = None
    if market.own_median_cents and market.own_n >= MIN_OWN_HISTORY:
        source = BaselineSource.OWN_HISTORY
        baseline = market.own_median_cents
        if market.own_stddev_cents:
            # Recorded for context only. It never sets a tier: on routes with steady prices a
            # routine dip is many standard deviations.
            z_score = (price_cents - baseline) / market.own_stddev_cents
            z_score = max(-9999.0, min(9999.0, round(z_score, 2)))
    elif market.google_low_cents:
        source = BaselineSource.GOOGLE_TYPICAL
        baseline = market.google_low_cents
    else:
        return None

    # Integer comparison, so a price exactly on a threshold always counts.
    discount = baseline - price_cents
    tier = next((t for t, pct in THRESHOLDS[source] if discount * 100 >= pct * baseline), None)
    if tier is None:
        return None
    pct_below = round(discount * 100 / baseline, 2)
    return Verdict(
        tier=tier,
        baseline_source=source,
        baseline_cents=baseline,
        baseline_n=market.own_n if source is BaselineSource.OWN_HISTORY else None,
        pct_below=pct_below,
        z_score=z_score,
        explanation=_explain(trip, price_cents, market, source, pct_below),
    )


def _explain(
    trip: Trip, price_cents: int, market: Market, source: BaselineSource, pct_below: float
) -> str:
    kind = "round trip" if trip.return_date else "one way"
    google_range = None
    if market.google_low_cents and market.google_high_cents:
        google_range = f"{dollars(market.google_low_cents)} to {dollars(market.google_high_cents)}"
    head = (
        f"{dollars(price_cents)} {kind} {trip.origin} to {trip.destination}, "
        f"{describe_dates(trip.depart_date, trip.return_date)}: {int(pct_below)}% below "
    )
    if source is BaselineSource.OWN_HISTORY and market.own_median_cents:
        text = (
            f"our 120-day median of {dollars(market.own_median_cents)} for that month "
            f"({market.own_n} price points)."
        )
        return head + text + (f" Google's typical range is {google_range}." if google_range else "")
    return head + (
        f"the low end of Google's typical range ({google_range})."
        if google_range
        else f"the low end of what Google calls typical ({dollars(market.google_low_cents or 0)})."
    )
