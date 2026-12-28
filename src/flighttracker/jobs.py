"""Scheduled jobs. Each one records a ``search_runs`` row so every number in the database can be
traced back to the run (and raw payload) that produced it.

Logging rule: these jobs run in GitHub Actions, whose logs are public on a public repo. Log only
counts and run ids, never routes, airports, dates or prices (those reveal travel plans). The
details are in the private database: look a run up with
``SELECT * FROM v_fares WHERE observation_id IN (SELECT id FROM fare_observations
WHERE search_run_id = <run id>)``. Enforced by tests/integration/test_pipeline.py.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial

from sqlalchemy import Engine

from flighttracker.analysis import deals as rules
from flighttracker.db import repositories as repo
from flighttracker.errors import safe_error_message
from flighttracker.ingest.mappers import map_serpapi
from flighttracker.models import Cabin, PriceInsight
from flighttracker.notify.email import Email, render_alerts
from flighttracker.sources.base import QuotaExceededError, SourceError, SourceName
from flighttracker.sources.serpapi import SerpApiClient

log = logging.getLogger(__name__)


@dataclass
class JobResult:
    requests_made: int = 0
    observations_saved: int = 0
    rejected: int = 0
    deals_found: int = 0
    skipped_reason: str | None = None


# ---------------------------------------------------------------------------
# verify: spend a small SerpApi budget on live prices across each watch's window
# ---------------------------------------------------------------------------
# Multiplying the day number by an irrational and keeping the fractional part scatters checks evenly
# instead of crawling through the window one day at a time. This pair was picked by measurement:
# over a 4-month window, three weeks of daily checks leave no gap longer than 7 days and try every
# trip length from 7 to 14 nights.
DATE_STEP = 0.6180339887498949  # golden ratio
NIGHTS_STEP = 0.4142135623730951  # sqrt(2)
REPEAT_STEP = 0.7548776662466927  # moves a second check on the same day somewhere else


def coverage_date(
    watch: repo.Watch, today: date, checks_today: int = 0
) -> tuple[date, date | None] | None:
    """The date pair to check next. Deterministic: it depends only on the watch, the day and how
    many times the route was already checked that day."""
    start = max(watch.depart_from, today + timedelta(days=1))
    if start > watch.depart_to:
        return None
    day = today.toordinal()
    shift = checks_today * REPEAT_STEP
    span = (watch.depart_to - start).days + 1
    depart = start + timedelta(days=int((day * DATE_STEP + shift) % 1 * span))
    if watch.trip_type == "one_way":
        return depart, None
    if watch.min_nights is None or watch.max_nights is None:
        raise ValueError(f"round-trip watch #{watch.id} has no nights range")
    if watch.return_by:
        lengths = range(watch.min_nights, watch.max_nights + 1)
        position = day * DATE_STEP + shift
        return _fitting_pair(start, watch.depart_to, lengths, watch.return_by, position)
    choices = watch.max_nights - watch.min_nights + 1
    nights = watch.min_nights + int((day * NIGHTS_STEP + shift) % 1 * choices)
    return depart, depart + timedelta(days=nights)


def _fitting_pair(
    start: date, depart_to: date, nights: range, return_by: date, position: float
) -> tuple[date, date] | None:
    """With a return-by date only some (departure, nights) pairs fit, so list them and step
    through the list instead of picking the date and length separately."""
    pairs = [
        (start + timedelta(days=d), start + timedelta(days=d + n))
        for d in range((depart_to - start).days + 1)
        for n in nights
        if start + timedelta(days=d + n) <= return_by
    ]
    return pairs[int(position % 1 * len(pairs))] if pairs else None


def pick_verification_targets(
    engine: Engine, watches: list[repo.Watch], limit: int, today: date
) -> list[tuple[repo.Watch, date, date | None]]:
    """Choose up to ``limit`` (watch, depart, return) targets. Watches that were checked
    live least recently go first, so the budget is shared fairly."""
    targets: list[tuple[repo.Watch, date, date | None]] = []
    seen: set[tuple[object, ...]] = set()
    with engine.connect() as conn:
        last_checked = {w.route_id: repo.last_live_check(conn, w.route_id) for w in watches}
        never = datetime.min.replace(tzinfo=UTC)  # never-checked routes sort first
        ordered = sorted(watches, key=lambda w: last_checked[w.route_id] or never)
        for watch in ordered:
            if len(targets) >= limit:
                break
            dates = coverage_date(watch, today, repo.route_checks_today(conn, watch.route_id))
            key = (watch.route_id, watch.trip_type, watch.cabin, dates)
            if dates and key not in seen:  # two people watching the same trip share one search
                seen.add(key)
                targets.append((watch, *dates))
    return targets


@dataclass(frozen=True)
class _Search:
    """One live search, saved."""

    fare: repo.Fare | None  # cheapest reasonable fare
    insight: PriceInsight | None


def _search_and_save(
    engine: Engine,
    client: SerpApiClient,
    run_id: int,
    result: JobResult,
    *,
    watch: repo.Watch,
    depart: date,
    ret: date | None,
    monthly_limit: int,
    fresh: bool = False,
) -> _Search:
    with engine.begin() as conn:
        if not repo.consume_quota(conn, SourceName.SERPAPI, 1, monthly_limit):
            raise QuotaExceededError("SerpApi monthly budget is spent")
    raw = client.search(
        origin=watch.origin,
        destination=watch.destination,
        outbound_date=depart,
        return_date=ret,
        cabin=watch.cabin,
        fresh=fresh,
    )
    result.requests_made += 1
    mapped = map_serpapi(
        raw.payload,
        origin=watch.origin,
        destination=watch.destination,
        depart_date=depart,
        return_date=ret,
        cabin=Cabin(watch.cabin),
    )
    result.rejected += sum(mapped.rejected.values())
    with engine.begin() as conn:
        raw_id = repo.save_raw(conn, run_id, raw)
        result.observations_saved += repo.save_fares(conn, run_id, raw_id, mapped.fares)
        if mapped.insight:
            repo.save_insight(conn, run_id, raw_id, mapped.insight)
        best = repo.cheapest_fares(conn, raw_id=raw_id)
    log.info(
        "verify run #%d search %d: %d live fares", run_id, result.requests_made, len(mapped.fares)
    )
    return _Search(best[0] if best else None, mapped.insight)


def _judge(engine: Engine, search: _Search) -> tuple[repo.Fare, rules.Verdict] | None:
    if search.fare is None:
        return None
    fare = search.fare
    with engine.connect() as conn:
        market = repo.market_for(conn, fare, search.insight)
    trip = rules.Trip(fare.origin, fare.destination, fare.depart_date, fare.return_date)
    verdict = rules.judge(trip, fare.price_cents, market)
    return (fare, verdict) if verdict else None


def _detect_deal(
    engine: Engine, result: JobResult, search: _Search, search_again: Callable[[], _Search]
) -> None:
    """Judge a search's best fare and save it if it's a deal. A suspected mistake fare is searched
    a second time: the second answer decides, and without one it's only reported as great."""
    found = _judge(engine, search)
    if found and found[1].tier is rules.Tier.MISTAKE:
        try:
            again = search_again()
        except (QuotaExceededError, SourceError) as exc:
            log.warning("mistake fare not re-checked: %s", exc)
            again = _Search(None, None)
        if again.fare is not None:
            found = _judge(engine, replace(again, insight=again.insight or search.insight))
        else:
            fare, verdict = found
            note = " Low enough to be a mistake fare, but a second search couldn't confirm it."
            found = (
                fare,
                replace(verdict, tier=rules.Tier.GREAT, explanation=verdict.explanation + note),
            )
    if found:
        with engine.begin() as conn:
            repo.save_deal(conn, found[0].observation_id, found[1])
        result.deals_found += 1


def run_verify(
    engine: Engine,
    client: SerpApiClient,
    *,
    max_searches: int,
    monthly_limit: int,
    today: date,
    daily_limit: int = 8,
) -> JobResult:
    result = JobResult()
    with engine.begin() as conn:
        watches = repo.list_watches(conn)
        left_today = daily_limit - repo.searches_today(conn, SourceName.SERPAPI)
    if not watches or max_searches == 0:
        result.skipped_reason = "no active watches" if not watches else "max_searches is 0"
        return result
    if left_today <= 0:
        result.skipped_reason = "today's share of the budget is spent"
        return result

    targets = pick_verification_targets(engine, watches, min(max_searches, left_today), today)
    with engine.begin() as conn:
        run_id = repo.start_run(conn, SourceName.SERPAPI, "verify")

    error: str | None = None
    try:
        for watch, depart, ret in targets:
            search = partial(
                _search_and_save,
                engine,
                client,
                run_id,
                result,
                watch=watch,
                depart=depart,
                ret=ret,
                monthly_limit=monthly_limit,
            )
            _detect_deal(engine, result, search(), partial(search, fresh=True))
    except QuotaExceededError as exc:
        result.skipped_reason = str(exc)
        log.warning("verify: %s", exc)
    except SourceError as exc:
        error = str(exc)
        log.error("verify failed: %s", exc)
    finally:
        status = "failed" if error else ("skipped" if result.requests_made == 0 else "succeeded")
        with engine.begin() as conn:
            repo.finish_run(
                conn,
                run_id,
                status=status,
                requests_made=result.requests_made,
                observations_saved=result.observations_saved,
                error=error or result.skipped_reason,
            )
    if error:
        raise SourceError(error)
    return result


# ---------------------------------------------------------------------------
# alert: email great deals, mistake fares and fares under a price limit
# ---------------------------------------------------------------------------
class AlertError(RuntimeError):
    """At least one alert email could not be sent."""


def run_alerts(engine: Engine, send: Callable[[Email, str], object]) -> int:
    """Email each user their pending alerts (one email per user). Returns the number of alerts.

    Alerts are recorded in the same transaction that sends the email: if sending fails, the record
    rolls back and the next run tries again. ``send`` also gets an idempotency key, so a retry after
    a lost response can't deliver the same email twice.
    """
    sent = failed = 0
    with engine.connect() as conn:
        users = repo.list_users(conn)
    for user_id, email, _tz in users:
        try:
            with engine.begin() as conn:
                alerts = repo.pending_alerts(conn, user_id)
                if not alerts:
                    continue
                repo.record_alerts(conn, user_id, alerts)
                ids = "-".join(str(i) for i in sorted(a.fare.observation_id for a in alerts))
                key = hashlib.sha256(f"{user_id}:{ids}".encode()).hexdigest()
                send(render_alerts(email, alerts), f"alert-{key}")
            sent += len(alerts)
        except Exception as exc:  # one user's failure must not block the others
            failed += 1
            log.error("alert email failed: %s", safe_error_message(exc))
    if failed:
        raise AlertError(f"{failed} alert email(s) failed; they will be retried next run")
    return sent
