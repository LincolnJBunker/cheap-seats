"""Deal detection and alerts against a real database, with SerpApi mocked."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
import respx
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError

from flighttracker import jobs
from flighttracker.db import repositories as repo
from flighttracker.models import TripType, WatchInput
from flighttracker.notify.email import Email
from flighttracker.sources.serpapi import SerpApiClient

pytestmark = pytest.mark.integration

TODAY = date(2026, 12, 16)
SERP_URL = "https://serpapi.com/search.json"


def payload(*prices: int, minutes: int = 900, low: int = 1000) -> dict[str, Any]:
    def flight(price: int) -> dict[str, Any]:
        legs = [{"flight_number": "DL 1"}, {"flight_number": "DL 2"}]
        return {"flights": legs, "total_duration": minutes, "price": price}

    return {
        "search_parameters": {"currency": "USD"},
        "best_flights": [flight(p) for p in prices],
        "price_insights": {
            "lowest_price": min(prices),
            "price_level": "low",
            "typical_price_range": [low, low + 400],
        },
    }


def add_watch(engine: Engine, *, limit: int | None = None, destination: str = "ZRH") -> UUID:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        repo.add_watch(
            conn,
            user_id,
            WatchInput(
                origin="SLC",
                destination=destination,
                trip_type=TripType.ONE_WAY,
                depart_from=date(2027, 5, 10),
                depart_to=date(2027, 5, 10),
                max_price_cents=limit * 100 if limit else None,
            ),
        )
    return user_id


def verify(engine: Engine, **kwargs: Any) -> jobs.JobResult:
    client = SerpApiClient("k", user_agent="test", sleep=lambda _: None)
    options = {"max_searches": 1, "monthly_limit": 240, "today": TODAY, **kwargs}
    return jobs.run_verify(engine, client, **options)


def mock(*responses: dict[str, Any] | int) -> respx.Route:
    return respx.get(SERP_URL).mock(
        side_effect=[
            httpx.Response(r) if isinstance(r, int) else httpx.Response(200, json=r)
            for r in responses
        ]
    )


def alert(engine: Engine) -> list[Email]:
    sent: list[Email] = []
    jobs.run_alerts(engine, lambda email, key: sent.append(email))
    return sent


def deals(engine: Engine) -> list[tuple[str, int, str]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT d.tier::text, fo.price_cents, d.explanation FROM deals d "
                "JOIN fare_observations fo ON fo.id = d.observation_id ORDER BY d.id"
            )
        )
        return [(r[0], r[1], r[2]) for r in rows]


@respx.mock
def test_great_deal_is_saved_and_emailed_once(engine: Engine) -> None:
    add_watch(engine)
    mock(payload(700, 1200))
    assert verify(engine).deals_found == 1
    [(tier, price, explanation)] = deals(engine)
    assert (tier, price) == ("great", 70_000)
    assert "30% below the low end of Google's typical range" in explanation

    [email] = alert(engine)
    assert email.subject == "Great deal: SLC to ZRH $700"
    assert explanation in email.text
    assert alert(engine) == []


@respx.mock
def test_good_deal_waits_for_the_digest(engine: Engine) -> None:
    user_id = add_watch(engine)
    mock(payload(850))
    verify(engine)
    assert [d[0] for d in deals(engine)] == ["good"]
    assert alert(engine) == []
    with engine.connect() as conn:
        found = repo.recent_deals(conn, repo.list_watches(conn, user_id), within_hours=72)
    assert [d.tier for d in found] == ["good"]


@respx.mock
def test_confirmed_mistake_fare(engine: Engine) -> None:
    add_watch(engine)
    route = mock(payload(400), payload(410))
    result = verify(engine)
    assert (result.requests_made, result.deals_found) == (2, 1)
    assert "no_cache" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["no_cache"] == "true"
    assert [d[:2] for d in deals(engine)] == [("mistake", 41_000)]
    [email] = alert(engine)
    assert email.subject.startswith("Possible mistake fare")


@respx.mock
def test_mistake_fare_that_is_gone_on_the_second_look(engine: Engine) -> None:
    add_watch(engine)
    mock(payload(400), payload(1100))
    verify(engine)
    assert deals(engine) == []
    assert alert(engine) == []


@respx.mock
@pytest.mark.parametrize("second", [400, {"error": "no results"}])
def test_unconfirmed_mistake_is_only_called_great(engine: Engine, second: Any) -> None:
    add_watch(engine)
    mock(payload(400), second)
    verify(engine)
    [(tier, _price, explanation)] = deals(engine)
    assert tier == "great"
    assert "couldn't confirm" in explanation


@respx.mock
def test_absurdly_long_itinerary_is_never_the_deal(engine: Engine) -> None:
    add_watch(engine)
    body = payload(900, 950, 990)
    body["other_flights"] = payload(500, minutes=3000)["best_flights"]
    mock(body)
    verify(engine)
    assert [d[:2] for d in deals(engine)] == [("good", 90_000)]


@respx.mock
def test_price_limit_alerts_without_a_deal(engine: Engine) -> None:
    add_watch(engine, limit=1300)
    mock(payload(1300))
    verify(engine)
    assert deals(engine) == []
    [email] = alert(engine)
    assert email.subject == "Under your limit: SLC to ZRH $1,300"


@respx.mock
def test_repeat_alerts_need_a_real_drop_or_a_week(engine: Engine) -> None:
    add_watch(engine, limit=1000)
    mock(payload(1000), payload(960), payload(950), payload(950))
    sent = []
    for _ in range(3):
        verify(engine)
        sent.append(len(alert(engine)))
    assert sent == [1, 0, 1]  # first time; 4% cheaper: quiet; 5% cheaper: tell me

    with engine.begin() as conn:
        conn.execute(text("UPDATE alerts_sent SET sent_at = now() - interval '8 days'"))
    verify(engine)
    assert len(alert(engine)) == 1


@respx.mock
def test_failed_email_is_retried_with_the_same_idempotency_key(engine: Engine) -> None:
    add_watch(engine)
    mock(payload(700))
    verify(engine)
    keys: list[str] = []

    def broken(_email: Email, key: str) -> None:
        keys.append(key)
        raise RuntimeError("Resend returned HTTP 500")

    with pytest.raises(jobs.AlertError):
        jobs.run_alerts(engine, broken)
    assert jobs.run_alerts(engine, lambda _e, key: keys.append(key)) == 1
    assert keys[0] == keys[1]


@respx.mock
def test_alerts_only_go_to_people_watching_the_trip(engine: Engine) -> None:
    add_watch(engine)
    with engine.begin() as conn:
        repo.add_user(conn, "someone-else@example.com")
    mock(payload(700))
    verify(engine)
    assert [e.to for e in alert(engine)] == ["me@example.com"]


@respx.mock
def test_daily_limit_counts_every_search(engine: Engine) -> None:
    add_watch(engine)
    route = mock(payload(1200), payload(1200), payload(1200))
    for _ in range(3):
        result = verify(engine, daily_limit=2)
    assert route.call_count == 2
    assert result.skipped_reason and "today" in result.skipped_reason


def test_set_and_remove_price_limit(engine: Engine) -> None:
    user_id = add_watch(engine)
    with engine.begin() as conn:
        stranger = repo.add_user(conn, "x@example.com")
        watch = repo.list_watches(conn, user_id)[0]
        assert not repo.set_max_price(conn, stranger, watch.id, 100)  # not their watch
        assert repo.set_max_price(conn, user_id, watch.id, 70_000)
        assert repo.list_watches(conn, user_id)[0].max_price_cents == 70_000
        assert repo.set_max_price(conn, user_id, watch.id, None)
        assert repo.list_watches(conn, user_id)[0].max_price_cents is None


@respx.mock
def test_whole_flow_works_with_only_the_worker_role(engine: Engine) -> None:
    """Production jobs log in as a member of ft_worker, not as the owner."""
    add_watch(engine, limit=800)
    mock(payload(700))
    worker = create_engine(engine.url, connect_args={"options": "-c role=ft_worker"})
    try:
        with worker.connect() as conn:
            assert conn.execute(text("SELECT current_user")).scalar() == "ft_worker"
        assert verify(worker).deals_found == 1
        assert len(alert(worker)) == 1
        with worker.connect() as conn:
            watches = repo.list_watches(conn)
            assert repo.watch_digest(conn, watches[0]).best_fare is not None
            assert len(repo.recent_deals(conn, watches, within_hours=72)) == 1
    finally:
        worker.dispose()


@respx.mock
def test_return_by_keeps_late_returns_out_of_alerts_and_digest(engine: Engine) -> None:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        repo.add_watch(
            conn,
            user_id,
            WatchInput(
                origin="SLC",
                destination="FCO",
                trip_type=TripType.ROUND_TRIP,
                depart_from=date(2027, 3, 4),
                depart_to=date(2027, 3, 7),
                min_nights=7,
                max_nights=9,
                return_by=date(2027, 3, 14),
                max_price_cents=100_000,
            ),
        )
        watch = repo.list_watches(conn, user_id)[0]
    assert watch.return_by == date(2027, 3, 14)
    route = mock(payload(700))
    verify(engine)
    ret = date.fromisoformat(route.calls[0].request.url.params["return_date"])
    assert ret <= date(2027, 3, 14)
    assert len(alert(engine)) == 1

    with engine.connect() as conn:
        fare = repo.best_fare(conn, watch)
    assert fare is not None
    late = replace(fare, return_date=date(2027, 3, 15))
    assert repo.fits(watch, fare) and not repo.fits(watch, late)


def test_database_rejects_a_return_by_no_trip_can_meet(engine: Engine) -> None:
    with engine.begin() as conn:
        user_id = repo.add_user(conn, "me@example.com")
        route_id = repo.get_or_create_route(conn, "SLC", "FCO")
    with pytest.raises(IntegrityError, match="watches_return_by_fits"), engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO watches (user_id, route_id, trip_type, depart_from, depart_to, "
                "min_nights, max_nights, return_by) VALUES (:u, :r, 'round_trip', "
                "'2027-03-04', '2027-03-07', 7, 9, '2027-03-10')"
            ),
            {"u": user_id, "r": route_id},
        )
