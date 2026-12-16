"""End-to-end: verify (SerpApi) -> stats -> digest, with HTTP mocked."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

from flighttracker import jobs
from flighttracker.db import repositories as repo
from flighttracker.errors import safe_error_message
from flighttracker.models import TripType, WatchInput
from flighttracker.notify.email import Email, render_digest
from flighttracker.sources.serpapi import SerpApiClient

pytestmark = pytest.mark.integration

TODAY = date(2026, 11, 18)
SERP_URL = "https://serpapi.com/search.json"


def no_sleep(_: float) -> None:
    return None


@respx.mock
def test_full_pipeline(engine: Engine, serp_payload: dict[str, Any]) -> None:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        repo.add_watch(
            conn,
            user_id,
            WatchInput(
                origin="SLC",
                destination="NRT",
                trip_type=TripType.ROUND_TRIP,
                depart_from=date(2027, 3, 1),
                depart_to=date(2027, 4, 15),
                min_nights=7,
                max_nights=14,
            ),
        )

    serp_route = respx.get(SERP_URL).mock(return_value=httpx.Response(200, json=serp_payload))

    # --- verify: today's coverage date (see coverage_date) ---
    serp = SerpApiClient("serp-secret", user_agent="test", sleep=no_sleep)
    verify = jobs.run_verify(engine, serp, max_searches=1, monthly_limit=240, today=TODAY)
    assert verify.requests_made == 1
    params = serp_route.calls.last.request.url.params
    depart = date.fromisoformat(params["outbound_date"])
    assert date(2027, 3, 1) <= depart <= date(2027, 4, 15)
    assert 7 <= (date.fromisoformat(params["return_date"]) - depart).days <= 14

    with engine.begin() as conn:
        # No credential ever reaches the database.
        stored = conn.execute(text("SELECT request_params::text FROM raw_responses")).scalars()
        assert all("secret" not in p for p in stored)
        # Every observation traces back to a run and a raw payload.
        orphans = conn.execute(
            text("SELECT count(*) FROM fare_observations WHERE raw_response_id IS NULL")
        ).scalar()
        assert orphans == 0
        runs = conn.execute(text("SELECT job, status::text FROM search_runs ORDER BY id")).all()
        assert [tuple(r) for r in runs] == [("verify", "succeeded")]
        assert repo.quota_status(conn, repo.SourceName.SERPAPI) == (1, 240)

        repo.refresh_route_stats(conn)
        digest = repo.watch_digest(conn, repo.list_watches(conn)[0])

    assert digest.best_fare is not None and digest.best_fare.price_cents == 64100
    assert digest.google_level == "low"
    assert digest.sample_n > 0

    email = render_digest("me@example.com", [digest], TODAY)
    assert "$641" in email.text and "$641" in email.html


@respx.mock
def test_verify_stops_when_budget_is_spent(engine: Engine, serp_payload: dict[str, Any]) -> None:
    with engine.begin() as conn:
        repo.add_watch(
            conn,
            repo.add_user(conn, "me@example.com"),
            WatchInput(
                origin="SLC",
                destination="LAX",
                trip_type=TripType.ONE_WAY,
                depart_from=date(2027, 1, 1),
                depart_to=date(2027, 1, 31),
            ),
        )
        assert repo.consume_quota(conn, repo.SourceName.SERPAPI, 3, 3)

    route = respx.get(SERP_URL).mock(return_value=httpx.Response(200, json=serp_payload))
    serp = SerpApiClient("k", user_agent="test", sleep=no_sleep)
    result = jobs.run_verify(engine, serp, max_searches=1, monthly_limit=3, today=TODAY)
    assert route.call_count == 0
    assert result.skipped_reason and "budget" in result.skipped_reason


@respx.mock
def test_empty_search_counts_as_a_check_so_the_next_route_gets_a_turn(engine: Engine) -> None:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        for destination in ("ZRH", "GVA"):
            repo.add_watch(
                conn,
                user_id,
                WatchInput(
                    origin="SLC",
                    destination=destination,
                    trip_type=TripType.ONE_WAY,
                    depart_from=date(2027, 5, 1),
                    depart_to=date(2027, 5, 31),
                ),
            )
    # What SerpApi sends when Google has no flights: HTTP 200, an error message, no fares.
    empty = {"error": "Google Flights hasn't returned any results for this query."}
    route = respx.get(SERP_URL).mock(return_value=httpx.Response(200, json=empty))
    serp = SerpApiClient("k", user_agent="test", sleep=no_sleep)

    for _ in range(3):
        result = jobs.run_verify(engine, serp, max_searches=1, monthly_limit=240, today=TODAY)
        assert (result.requests_made, result.observations_saved) == (1, 0)

    searched = [call.request.url.params["arrival_id"] for call in route.calls]
    assert sorted(searched[:2]) == ["GVA", "ZRH"]  # the empty route doesn't keep the budget
    assert searched[2] == searched[0]  # ...but it still gets its next turn


# Strings that would reveal travel plans if they appeared in (public) GitHub Actions logs.
PRIVATE_STRINGS = (
    "SLC",
    "NRT",
    "HND",
    "2027-03",
    "2027-04",
    "641",
    "me@example.com",
    "api_key",
    "serp-secret",
)


@respx.mock
def test_job_logs_never_reveal_routes_dates_or_prices(
    engine: Engine,
    serp_payload: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        repo.add_watch(
            conn,
            user_id,
            WatchInput(
                origin="SLC",
                destination="NRT",
                trip_type=TripType.ROUND_TRIP,
                depart_from=date(2027, 3, 1),
                depart_to=date(2027, 4, 15),
                min_nights=7,
                max_nights=14,
            ),
        )
    # First SerpApi call is rate limited, so the retry warning path is logged too.
    respx.get(SERP_URL).mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json=serp_payload)]
    )

    caplog.set_level(logging.DEBUG)
    jobs.run_verify(
        engine,
        SerpApiClient("serp-secret", user_agent="test", sleep=no_sleep),
        max_searches=1,
        monthly_limit=240,
        today=TODAY,
    )

    # Alerts: one failure (logged) and one success.
    with engine.begin() as conn:
        watch = repo.list_watches(conn)[0]
        repo.set_max_price(conn, watch.user_id, watch.id, 70_000)

    def broken(message: Email, _key: str) -> None:
        raise RuntimeError(f"could not send {message.subject} to {message.to}")

    with pytest.raises(jobs.AlertError) as failure:
        jobs.run_alerts(engine, broken)
    assert not any(p in str(failure.value) for p in PRIVATE_STRINGS)
    assert jobs.run_alerts(engine, lambda _message, _key: None) == 1

    assert "alert email failed" in caplog.text
    assert "verify run #" in caplog.text  # logging did happen
    leaked = [s for s in PRIVATE_STRINGS if s in caplog.text]
    assert leaked == [], f"private values in logs: {leaked}"


def test_database_errors_are_reported_without_private_values(engine: Engine) -> None:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        route_id = repo.get_or_create_route(conn, "SLC", "NRT")
    with pytest.raises(IntegrityError) as excinfo, engine.begin() as conn:
        # Round trip without nights violates watches_nights_match_trip_type.
        conn.execute(
            text(
                "INSERT INTO watches (user_id, route_id, trip_type, depart_from, depart_to) "
                "VALUES (:u, :r, 'round_trip', :f, :t)"
            ),
            {"u": user_id, "r": route_id, "f": "2027-03-01", "t": "2027-03-09"},
        )
    raw = str(excinfo.value)
    assert "hidden due to hide_parameters" in raw  # SQLAlchemy's copy of the values is hidden
    assert "2027-03-01" in raw  # ...but Postgres's "Failing row contains" detail is not,

    safe = safe_error_message(excinfo.value)  # ...which is why the CLI prints this instead.
    assert "constraint=watches_nights_match_trip_type" in safe
    assert "SQLSTATE 23514" in safe
    assert not any(v in safe for v in ("2027-03-01", "2027-03-09", str(user_id)))
