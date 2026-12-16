"""Render and send emails.

Templates use Jinja2 with autoescaping on: airline and seller names come from third-party APIs and
are treated as untrusted. Sending goes through Resend's HTTPS API.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from urllib.parse import urlencode

import httpx
from jinja2 import Environment, PackageLoader, StrictUndefined

from flighttracker.analysis.deals import describe_dates
from flighttracker.db.repositories import Alert, Deal, Fare, WatchDigest

RESEND_URL = "https://api.resend.com/emails"

TIER_LABELS = {
    "mistake": "Possible mistake fare",
    "great": "Great deal",
    "good": "Good deal",
}

_env = Environment(
    loader=PackageLoader("flighttracker.notify", "templates"),
    # Escape everything except plain-text templates (fail safe: unknown names are escaped).
    autoescape=lambda name: name is None or not name.endswith(".txt.j2"),  # noqa: S701
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def dollars(cents: int | None) -> str:
    return "n/a" if cents is None else f"${cents / 100:,.0f}"


def google_flights_url(fare: Fare) -> str:
    """A Google Flights search for this trip, for the reader to open themselves."""
    query = f"Flights from {fare.origin} to {fare.destination} on {fare.depart_date.isoformat()}"
    query += f" through {fare.return_date.isoformat()}" if fare.return_date else " one way"
    if fare.cabin != "economy":
        query += f" {fare.cabin.replace('_', ' ')}"
    return "https://www.google.com/travel/flights?" + urlencode({"q": query})


def fare_details(fare: Fare) -> str:
    """e.g. "1 stop, 15h 45m outbound, DL,AF"."""
    if fare.stops is None:
        parts = ["stops unknown"]
    else:
        parts = [
            "nonstop" if fare.stops == 0 else f"{fare.stops} stop{'s' if fare.stops > 1 else ''}"
        ]
    if fare.duration_min:
        parts.append(f"{fare.duration_min // 60}h {fare.duration_min % 60:02d}m outbound")
    if fare.carriers:
        parts.append(fare.carriers)
    return ", ".join(parts)


_env.filters["dollars"] = dollars
_env.filters["google_flights_url"] = google_flights_url
_env.filters["fare_details"] = fare_details
_env.filters["trip_dates"] = lambda fare: describe_dates(fare.depart_date, fare.return_date)
_env.globals["tier_labels"] = TIER_LABELS


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    html: str
    text: str


def render_alerts(to: str, alerts: list[Alert]) -> Email:
    first = alerts[0]
    label = TIER_LABELS[first.deal.tier] if first.deal else "Under your limit"
    subject = (
        f"{label}: {first.fare.origin} to {first.fare.destination} "
        f"{dollars(first.fare.price_cents)}"
    )
    if len(alerts) > 1:
        subject += f" (+{len(alerts) - 1} more)"
    return Email(
        to=to,
        subject=subject,
        html=_env.get_template("alert.html.j2").render(alerts=alerts),
        text=_env.get_template("alert.txt.j2").render(alerts=alerts),
    )


def render_test_alert(to: str) -> Email:
    """An alert with made-up data, to check delivery without waiting for a real deal."""
    fare = Fare(
        observation_id=0,
        route_id=0,
        origin="AAA",
        destination="BBB",
        trip_type="round_trip",
        cabin="economy",
        price_cents=12_300,
        currency="USD",
        depart_date=date(2030, 1, 1),
        return_date=date(2030, 1, 8),
        stops=1,
        duration_min=300,
        carriers="ZZ",
        observed_at=datetime(2030, 1, 1, tzinfo=UTC),
    )
    deal = Deal(0, fare, "great", 30.0, "This is a test with made-up data. Real alerts look alike.")
    email = render_alerts(to, [Alert(fare, deal, None)])
    return replace(email, subject="TEST: flight alerts are working")


def render_digest(
    to: str, digests: list[WatchDigest], today: date, deals: list[Deal] | None = None
) -> Email:
    deals = deals or []
    context = {"digests": digests, "today": today, "deals": deals}
    found = f"{len(deals)} deal{'' if len(deals) == 1 else 's'}" if deals else "no new deals"
    return Email(
        to=to,
        subject=f"Flight digest {today.isoformat()}: {found}",
        html=_env.get_template("digest.html.j2").render(**context),
        text=_env.get_template("digest.txt.j2").render(**context),
    )


def send_via_resend(
    email: Email,
    *,
    api_key: str,
    sender: str,
    idempotency_key: str | None = None,
    timeout: float = 20.0,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key  # Resend drops repeats for 24 hours
    response = httpx.post(
        RESEND_URL,
        headers=headers,
        json={
            "from": sender,
            "to": [email.to],
            "subject": email.subject,
            "html": email.html,
            "text": email.text,
        },
        timeout=timeout,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"Resend returned HTTP {response.status_code}")
    return str(response.json().get("id", ""))
