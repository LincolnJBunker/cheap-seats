"""Scheduled jobs. Each one records a ``search_runs`` row so every number in the database can be
traced back to the run (and raw payload) that produced it.

Logging rule: these jobs run in GitHub Actions, whose logs are public on a public repo. Log only
counts and run ids, never routes, airports, dates or prices (those reveal travel plans). The
details are in the private database: look a run up with
``SELECT * FROM v_fares WHERE observation_id IN (SELECT id FROM fare_observations
WHERE search_run_id = <run id>)``. Enforced by tests/integration/test_pipeline.py.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Engine

from flighttracker.db import repositories as repo
from flighttracker.ingest.mappers import map_serpapi
from flighttracker.models import Cabin
from flighttracker.sources.base import QuotaExceededError, SourceError, SourceName
from flighttracker.sources.serpapi import SerpApiClient

log = logging.getLogger(__name__)


@dataclass
class JobResult:
    requests_made: int = 0
    observations_saved: int = 0
    rejected: int = 0
    skipped_reason: str | None = None


# ---------------------------------------------------------------------------
# verify: spend a small SerpApi budget on live prices across each watch's window
# ---------------------------------------------------------------------------
def coverage_date(watch: repo.Watch, today: date) -> tuple[date, date | None] | None:
    """The date pair to check today: walk through the window one day per calendar day so repeated
    runs gradually cover it (deterministic, no randomness)."""
    start = max(watch.depart_from, today + timedelta(days=1))
    if start > watch.depart_to:
        return None
    span = (watch.depart_to - start).days + 1
    depart = start + timedelta(days=today.toordinal() % span)
    if watch.trip_type == "one_way":
        return depart, None
    if watch.min_nights is None or watch.max_nights is None:
        raise ValueError(f"round-trip watch #{watch.id} has no nights range")
    nights = (watch.min_nights + watch.max_nights) // 2
    return depart, depart + timedelta(days=nights)


def pick_verification_targets(
    engine: Engine, watches: list[repo.Watch], limit: int, today: date
) -> list[tuple[repo.Watch, date, date | None]]:
    """Choose up to ``limit`` (watch, depart, return) targets. Watches that were checked
    live least recently go first, so the budget is shared fairly."""
    targets: list[tuple[repo.Watch, date, date | None]] = []
    with engine.connect() as conn:
        last_checked = {w.route_id: repo.last_live_check(conn, w.route_id) for w in watches}
        never = datetime.min.replace(tzinfo=UTC)  # never-checked routes sort first
        ordered = sorted(watches, key=lambda w: last_checked[w.route_id] or never)
        for watch in ordered:
            if len(targets) >= limit:
                break
            dates = coverage_date(watch, today)
            if dates:
                targets.append((watch, *dates))
    return targets


def run_verify(
    engine: Engine, client: SerpApiClient, *, max_searches: int, monthly_limit: int, today: date
) -> JobResult:
    result = JobResult()
    with engine.begin() as conn:
        watches = repo.list_watches(conn)
    if not watches or max_searches == 0:
        result.skipped_reason = "no active watches" if not watches else "max_searches is 0"
        return result

    targets = pick_verification_targets(engine, watches, max_searches, today)
    with engine.begin() as conn:
        run_id = repo.start_run(conn, SourceName.SERPAPI, "verify")

    error: str | None = None
    try:
        for watch, depart, ret in targets:
            with engine.begin() as conn:
                if not repo.consume_quota(conn, SourceName.SERPAPI, 1, monthly_limit):
                    raise QuotaExceededError("SerpApi monthly budget is spent")
            raw = client.search(
                origin=watch.origin,
                destination=watch.destination,
                outbound_date=depart,
                return_date=ret,
                cabin=watch.cabin,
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
            log.info(
                "verify run #%d search %d: %d live fares",
                run_id,
                result.requests_made,
                len(mapped.fares),
            )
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
