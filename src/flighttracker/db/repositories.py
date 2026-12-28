"""All SQL the application runs. Every value is a bound parameter; no SQL is built from strings.

Functions take an open ``Connection`` so callers control transaction boundaries.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from flighttracker.analysis import deals as rules
from flighttracker.models import NormalizedFare, PriceInsight, WatchInput
from flighttracker.sources.base import RawResponse, SourceName


# ---------------------------------------------------------------------------
# Runs and raw payloads
# ---------------------------------------------------------------------------
def start_run(conn: Connection, source: SourceName, job: str) -> int:
    row = conn.execute(
        text("INSERT INTO search_runs (source, job) VALUES (:source, :job) RETURNING id"),
        {"source": source.value, "job": job},
    ).one()
    return int(row.id)


def finish_run(
    conn: Connection,
    run_id: int,
    *,
    status: str,
    requests_made: int,
    observations_saved: int,
    error: str | None = None,
) -> None:
    conn.execute(
        text(
            """
            UPDATE search_runs
               SET status = CAST(:status AS run_status), finished_at = now(),
                   requests_made = :requests, observations_saved = :saved, error = :error
             WHERE id = :id
            """
        ),
        {
            "status": status,
            "requests": requests_made,
            "saved": observations_saved,
            "error": error[:2000] if error else None,
            "id": run_id,
        },
    )


def save_raw(conn: Connection, run_id: int, raw: RawResponse) -> int:
    row = conn.execute(
        text(
            """
            INSERT INTO raw_responses
                (search_run_id, endpoint, request_params, http_status, payload, payload_sha256)
            VALUES (:run, :endpoint, CAST(:params AS jsonb), :status, CAST(:payload AS jsonb), :sha)
            RETURNING id
            """
        ),
        {
            "run": run_id,
            "endpoint": raw.endpoint,
            "params": json.dumps(raw.request_params, default=str),
            "status": raw.http_status,
            "payload": json.dumps(raw.payload),
            "sha": raw.sha256,
        },
    ).one()
    return int(row.id)


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------
def get_or_create_route(conn: Connection, origin: str, destination: str) -> int:
    row = conn.execute(
        text("SELECT fn_get_or_create_route(:o, :d) AS id"), {"o": origin, "d": destination}
    ).one()
    return int(row.id)


def save_fares(
    conn: Connection, run_id: int, raw_id: int | None, fares: list[NormalizedFare]
) -> int:
    route_ids: dict[tuple[str, str], int] = {}
    for fare in fares:
        key = (fare.origin, fare.destination)
        if key not in route_ids:
            route_ids[key] = get_or_create_route(conn, *key)
        obs = conn.execute(
            text(
                """
                INSERT INTO fare_observations
                    (route_id, search_run_id, raw_response_id, trip_type, cabin, depart_date,
                     return_date, price_cents, currency, stops, duration_min)
                VALUES (:route, :run, :raw, CAST(:trip AS trip_type), CAST(:cabin AS cabin_class),
                        :depart, :ret, :price, :currency, :stops, :duration)
                RETURNING id
                """
            ),
            {
                "route": route_ids[key],
                "run": run_id,
                "raw": raw_id,
                "trip": fare.trip_type.value,
                "cabin": fare.cabin.value,
                "depart": fare.depart_date,
                "ret": fare.return_date,
                "price": fare.price_cents,
                "currency": fare.currency,
                "stops": fare.stops,
                "duration": fare.duration_min,
            },
        ).one()
        for code in fare.carriers:
            # Placeholder airline row (name = code) if we haven't seen this carrier before.
            conn.execute(
                text("INSERT INTO airlines (iata, name) VALUES (:c, :name) ON CONFLICT DO NOTHING"),
                {"c": code, "name": code},
            )
            conn.execute(
                text(
                    "INSERT INTO fare_carriers (observation_id, airline_iata) VALUES (:o, :c) "
                    "ON CONFLICT DO NOTHING"
                ),
                {"o": obs.id, "c": code},
            )
    return len(fares)


def save_insight(conn: Connection, run_id: int, raw_id: int | None, insight: PriceInsight) -> None:
    route_id = get_or_create_route(conn, insight.origin, insight.destination)
    conn.execute(
        text(
            """
            INSERT INTO route_price_insights
                (route_id, search_run_id, raw_response_id, trip_type, cabin, depart_date,
                 return_date, lowest_price_cents, level, typical_low_cents, typical_high_cents)
            VALUES (:route, :run, :raw, CAST(:trip AS trip_type), CAST(:cabin AS cabin_class),
                    :depart, :ret, :lowest, CAST(:level AS price_level), :low, :high)
            """
        ),
        {
            "route": route_id,
            "run": run_id,
            "raw": raw_id,
            "trip": insight.trip_type.value,
            "cabin": insight.cabin.value,
            "depart": insight.depart_date,
            "ret": insight.return_date,
            "lowest": insight.lowest_price_cents,
            "level": insight.level.value if insight.level else None,
            "low": insight.typical_low_cents,
            "high": insight.typical_high_cents,
        },
    )


def consume_quota(conn: Connection, source: SourceName, n: int, monthly_limit: int) -> bool:
    row = conn.execute(
        text("SELECT fn_consume_quota(CAST(:s AS fare_source), :n, :limit) AS ok"),
        {"s": source.value, "n": n, "limit": monthly_limit},
    ).one()
    return bool(row.ok)


def quota_status(conn: Connection, source: SourceName) -> tuple[int, int] | None:
    row = conn.execute(
        text(
            """
            SELECT used, monthly_limit FROM api_quota
             WHERE source = CAST(:s AS fare_source)
               AND period_start = date_trunc('month', now() AT TIME ZONE 'UTC')::date
            """
        ),
        {"s": source.value},
    ).one_or_none()
    return (int(row.used), int(row.monthly_limit)) if row else None


def refresh_route_stats(conn: Connection) -> None:
    conn.execute(text("SELECT sp_refresh_route_stats()"))


def purge_raw_responses(conn: Connection, days: int) -> int:
    row = conn.execute(text("SELECT fn_purge_raw_responses(:d) AS n"), {"d": days}).one()
    return int(row.n)


# ---------------------------------------------------------------------------
# Users and watches
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Watch:
    id: int
    user_id: UUID
    route_id: int
    origin: str
    destination: str
    trip_type: str
    cabin: str
    depart_from: date
    depart_to: date
    min_nights: int | None
    max_nights: int | None
    max_price_cents: int | None
    return_by: date | None = None  # round trips only: be home by this date


WATCH_COLUMNS = """
    w.id, w.user_id, w.route_id, r.origin, r.destination, w.trip_type::text AS trip_type,
    w.cabin::text AS cabin, w.depart_from, w.depart_to, w.min_nights, w.max_nights,
    w.max_price_cents, w.return_by
"""


def _watch(row: Any) -> Watch:
    return Watch(**row._mapping)


def add_user(conn: Connection, email: str, tz: str = "America/Denver") -> UUID:
    row = conn.execute(
        text(
            """
            INSERT INTO users (email, tz) VALUES (:email, :tz)
            ON CONFLICT (email) DO UPDATE SET tz = EXCLUDED.tz
            RETURNING id
            """
        ),
        {"email": email, "tz": tz},
    ).one()
    return UUID(str(row.id))


def get_user_id(conn: Connection, email: str) -> UUID | None:
    row = conn.execute(
        text("SELECT id FROM users WHERE email = :email"), {"email": email}
    ).one_or_none()
    return UUID(str(row.id)) if row else None


def list_users(conn: Connection) -> list[tuple[UUID, str, str]]:
    rows = conn.execute(text("SELECT id, email::text AS email, tz FROM users ORDER BY created_at"))
    return [(UUID(str(r.id)), r.email, r.tz) for r in rows]


def add_watch(conn: Connection, user_id: UUID, watch: WatchInput) -> int:
    route_id = get_or_create_route(conn, watch.origin, watch.destination)
    row = conn.execute(
        text(
            """
            INSERT INTO watches (user_id, route_id, trip_type, cabin, depart_from, depart_to,
                                 min_nights, max_nights, max_price_cents, return_by)
            VALUES (:user, :route, CAST(:trip AS trip_type), CAST(:cabin AS cabin_class),
                    :dfrom, :dto, :minn, :maxn, :maxp, :rby)
            RETURNING id
            """
        ),
        {
            "user": user_id,
            "route": route_id,
            "trip": watch.trip_type.value,
            "cabin": watch.cabin.value,
            "dfrom": watch.depart_from,
            "dto": watch.depart_to,
            "minn": watch.min_nights,
            "maxn": watch.max_nights,
            "maxp": watch.max_price_cents,
            "rby": watch.return_by,
        },
    ).one()
    return int(row.id)


def list_watches(conn: Connection, user_id: UUID | None = None) -> list[Watch]:
    rows = conn.execute(
        text(
            f"""
            SELECT {WATCH_COLUMNS}
              FROM watches w JOIN routes r ON r.id = w.route_id
             WHERE w.active AND (CAST(:user AS uuid) IS NULL OR w.user_id = CAST(:user AS uuid))
             ORDER BY w.id
            """  # noqa: S608 - WATCH_COLUMNS is a module constant; values are bound
        ),
        {"user": user_id},
    )
    return [_watch(r) for r in rows]


def set_max_price(
    conn: Connection, user_id: UUID, watch_id: int, max_price_cents: int | None
) -> bool:
    result = conn.execute(
        text(
            "UPDATE watches SET max_price_cents = :price "
            "WHERE id = :id AND user_id = :user AND active"
        ),
        {"price": max_price_cents, "id": watch_id, "user": user_id},
    )
    return result.rowcount == 1


def deactivate_watch(conn: Connection, user_id: UUID, watch_id: int) -> bool:
    result = conn.execute(
        text("UPDATE watches SET active = false WHERE id = :id AND user_id = :user AND active"),
        {"id": watch_id, "user": user_id},
    )
    return result.rowcount == 1


# ---------------------------------------------------------------------------
# Verify-job helpers
# ---------------------------------------------------------------------------
def last_live_check(conn: Connection, route_id: int) -> datetime | None:
    """When this route was last searched live, whether or not the search found any fares.

    Counting only saved fares would leave a route with no results looking overdue forever, so it
    would win every turn and use up the budget. Raw responses record empty searches too; fares
    cover anything older than the raw retention window.
    """
    row = conn.execute(
        text(
            """
            SELECT GREATEST(  -- ignores NULLs
                (SELECT max(fo.observed_at)
                   FROM fare_observations fo JOIN search_runs sr ON sr.id = fo.search_run_id
                  WHERE fo.route_id = r.id AND sr.source = 'serpapi'),
                (SELECT max(rr.fetched_at)
                   FROM raw_responses rr JOIN search_runs sr ON sr.id = rr.search_run_id
                  WHERE sr.source = 'serpapi'
                    AND rr.request_params ->> 'departure_id' = r.origin
                    AND rr.request_params ->> 'arrival_id' = r.destination)
            ) AS last
              FROM routes r
             WHERE r.id = :route
            """
        ),
        {"route": route_id},
    ).one()
    return row.last  # type: ignore[no-any-return]


def searches_today(conn: Connection, source: SourceName) -> int:
    row = conn.execute(
        text(
            """
            SELECT COALESCE(sum(requests_made), 0) AS n FROM search_runs
             WHERE source = CAST(:s AS fare_source)
               AND started_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
            """
        ),
        {"s": source.value},
    ).one()
    return int(row.n)


def route_checks_today(conn: Connection, route_id: int) -> int:
    row = conn.execute(
        text(
            """
            SELECT count(*) AS n
              FROM raw_responses rr
              JOIN search_runs sr ON sr.id = rr.search_run_id AND sr.source = 'serpapi'
              JOIN routes r ON rr.request_params ->> 'departure_id' = r.origin
                           AND rr.request_params ->> 'arrival_id' = r.destination
             WHERE r.id = :route
               AND rr.fetched_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
            """
        ),
        {"route": route_id},
    ).one()
    return int(row.n)


# ---------------------------------------------------------------------------
# Fares worth judging
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Fare:
    observation_id: int
    route_id: int
    origin: str
    destination: str
    trip_type: str
    cabin: str
    price_cents: int
    currency: str
    depart_date: date
    return_date: date | None
    stops: int | None
    duration_min: int | None
    carriers: str | None
    observed_at: datetime

    @property
    def trip_key(self) -> tuple[int, str, str, date, date | None]:
        return (self.route_id, self.trip_type, self.cabin, self.depart_date, self.return_date)


def fits(watch: Watch, fare: Fare) -> bool:
    if (watch.route_id, watch.trip_type, watch.cabin) != (
        fare.route_id,
        fare.trip_type,
        fare.cabin,
    ):
        return False
    if not watch.depart_from <= fare.depart_date <= watch.depart_to:
        return False
    if watch.return_by and (fare.return_date is None or fare.return_date > watch.return_by):
        return False
    if watch.min_nights is None or watch.max_nights is None or fare.return_date is None:
        return True
    return watch.min_nights <= (fare.return_date - fare.depart_date).days <= watch.max_nights


def cheapest_fares(
    conn: Connection, *, raw_id: int | None = None, within_hours: int | None = None
) -> list[Fare]:
    """The cheapest reasonable live fare from each search, oldest first.

    Reasonable: priced in USD, at most MAX_STOPS stops, and shorter than MAX_DURATION_RATIO times
    the route's median duration. Pass ``raw_id`` for one search or ``within_hours`` for recent ones.
    """
    rows = conn.execute(
        text(
            """
            WITH picked AS (
                SELECT DISTINCT ON (fo.search_run_id, fo.raw_response_id, fo.route_id,
                                    fo.trip_type, fo.cabin, fo.depart_date, fo.return_date)
                       fo.*
                  FROM fare_observations fo
                  JOIN search_runs sr ON sr.id = fo.search_run_id AND sr.source = 'serpapi'
                  LEFT JOIN LATERAL (
                      SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY d.duration_min) AS minutes
                        FROM fare_observations d
                       WHERE d.route_id = fo.route_id AND d.trip_type = fo.trip_type
                         AND d.observed_at >= now() - interval '120 days'
                  ) typical ON true
                 WHERE (CAST(:raw AS bigint) IS NULL OR fo.raw_response_id = :raw)
                   AND (CAST(:hours AS int) IS NULL
                        OR fo.observed_at >= now() - make_interval(hours => :hours))
                   AND fo.currency = 'USD'
                   AND (fo.stops IS NULL OR fo.stops <= :max_stops)
                   AND (fo.duration_min IS NULL OR typical.minutes IS NULL
                        OR fo.duration_min < typical.minutes * :ratio)
                 ORDER BY fo.search_run_id, fo.raw_response_id, fo.route_id, fo.trip_type, fo.cabin,
                          fo.depart_date, fo.return_date, fo.price_cents, fo.duration_min
            )
            SELECT p.id AS observation_id, p.route_id, r.origin, r.destination,
                   p.trip_type::text AS trip_type, p.cabin::text AS cabin, p.price_cents,
                   p.currency, p.depart_date, p.return_date, p.stops, p.duration_min,
                   (SELECT string_agg(fc.airline_iata, ',' ORDER BY fc.airline_iata)
                      FROM fare_carriers fc WHERE fc.observation_id = p.id) AS carriers,
                   p.observed_at
              FROM picked p JOIN routes r ON r.id = p.route_id
             ORDER BY p.observed_at, p.id
            """
        ),
        {
            "raw": raw_id,
            "hours": within_hours,
            "max_stops": rules.MAX_STOPS,
            "ratio": rules.MAX_DURATION_RATIO,
        },
    )
    return [Fare(**r._mapping) for r in rows]


def latest_per_trip(fares: list[Fare]) -> list[Fare]:
    """Keep only the newest price for each trip: an older, lower price is no longer on offer."""
    return list({f.trip_key: f for f in sorted(fares, key=lambda f: f.observed_at)}.values())


# ---------------------------------------------------------------------------
# Deals
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Deal:
    id: int
    fare: Fare
    tier: str
    pct_below: float
    explanation: str


def market_for(conn: Connection, fare: Fare, insight: PriceInsight | None) -> rules.Market:
    """Normal prices for this fare's route and departure month (our history and Google's range)."""
    row = conn.execute(
        text(
            """
            SELECT n, median_cents, stddev_cents FROM route_price_stats
             WHERE route_id = :route AND trip_type = CAST(:trip AS trip_type)
               AND cabin = CAST(:cabin AS cabin_class)
               AND depart_month = date_trunc('month', CAST(:depart AS date))::date
            """
        ),
        {
            "route": fare.route_id,
            "trip": fare.trip_type,
            "cabin": fare.cabin,
            "depart": fare.depart_date,
        },
    ).one_or_none()
    return rules.Market(
        own_n=row.n if row else 0,
        own_median_cents=row.median_cents if row else None,
        own_stddev_cents=row.stddev_cents if row else None,
        google_low_cents=insight.typical_low_cents if insight else None,
        google_high_cents=insight.typical_high_cents if insight else None,
    )


def save_deal(conn: Connection, observation_id: int, verdict: rules.Verdict) -> None:
    conn.execute(
        text(
            """
            INSERT INTO deals (observation_id, tier, baseline_source, baseline_cents, baseline_n,
                               pct_below, z_score, rule_version, explanation)
            VALUES (:obs, CAST(:tier AS deal_tier), CAST(:source AS baseline_source), :baseline,
                    :n, :pct, :z, :version, :explanation)
            ON CONFLICT ON CONSTRAINT deals_one_per_observation_rule DO NOTHING
            """
        ),
        {
            "obs": observation_id,
            "tier": verdict.tier.value,
            "source": verdict.baseline_source.value,
            "baseline": verdict.baseline_cents,
            "n": verdict.baseline_n,
            "pct": verdict.pct_below,
            "z": verdict.z_score,
            "version": rules.RULE_VERSION,
            "explanation": verdict.explanation,
        },
    )


def _deals_by_observation(conn: Connection, fares: list[Fare]) -> dict[int, Deal]:
    rows = conn.execute(
        text(
            """
            SELECT id, observation_id, tier::text AS tier, pct_below, explanation
              FROM deals
             WHERE observation_id = ANY(CAST(:ids AS bigint[])) AND rule_version = :version
            """
        ),
        {"ids": [f.observation_id for f in fares], "version": rules.RULE_VERSION},
    ).all()
    by_id = {f.observation_id: f for f in fares}
    return {
        r.observation_id: Deal(
            r.id, by_id[r.observation_id], r.tier, float(r.pct_below), r.explanation
        )
        for r in rows
    }


def recent_deals(conn: Connection, watches: list[Watch], within_hours: int) -> list[Deal]:
    """Deals that fit these watches and haven't been superseded by a newer price, best first."""
    fares = [
        f
        for f in latest_per_trip(cheapest_fares(conn, within_hours=within_hours))
        if any(fits(w, f) for w in watches)
    ]
    return sorted(_deals_by_observation(conn, fares).values(), key=lambda d: -d.pct_below)


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------
INSTANT_TIERS = frozenset({rules.Tier.GREAT.value, rules.Tier.MISTAKE.value})


@dataclass(frozen=True)
class Alert:
    fare: Fare
    deal: Deal | None  # set when it's a great or mistake fare
    limit_watch: Watch | None  # set when it's at or under that watch's price limit


def pending_alerts(
    conn: Connection, user_id: UUID, *, within_hours: int = 24, quiet_days: int = 7
) -> list[Alert]:
    """Recent fares this user should hear about now.

    Read from the database rather than handed over by the search job, so an alert whose email
    failed is picked up by the next run. A trip already alerted in the last ``quiet_days`` is
    skipped unless it's now at least 5% cheaper.
    """
    watches = list_watches(conn, user_id)
    fares = latest_per_trip(cheapest_fares(conn, within_hours=within_hours))
    deals = _deals_by_observation(conn, fares)
    alerts: list[Alert] = []
    for fare in fares:
        matching = [w for w in watches if fits(w, fare)]
        deal = deals.get(fare.observation_id)
        if not matching or (deal and deal.tier not in INSTANT_TIERS):
            deal = None
        limit_watch = next(
            (w for w in matching if w.max_price_cents and fare.price_cents <= w.max_price_cents),
            None,
        )
        if (deal or limit_watch) and not _recently_alerted(conn, user_id, fare, quiet_days):
            alerts.append(Alert(fare, deal, limit_watch))
    order = {rules.Tier.MISTAKE.value: 0, rules.Tier.GREAT.value: 1}
    return sorted(alerts, key=lambda a: (order[a.deal.tier] if a.deal else 2, a.fare.price_cents))


def _recently_alerted(conn: Connection, user_id: UUID, fare: Fare, quiet_days: int) -> bool:
    row = conn.execute(
        text(
            """
            SELECT EXISTS (
                SELECT 1 FROM alerts_sent a JOIN fare_observations fo ON fo.id = a.observation_id
                 WHERE a.user_id = :user
                   AND a.sent_at >= now() - make_interval(days => :days)
                   AND fo.route_id = :route
                   AND fo.trip_type = CAST(:trip AS trip_type)
                   AND fo.cabin = CAST(:cabin AS cabin_class)
                   AND fo.depart_date = :depart
                   AND fo.return_date IS NOT DISTINCT FROM CAST(:ret AS date)
                   AND :price * 100 > fo.price_cents::bigint * 95
            ) AS sent
            """
        ),
        {
            "user": user_id,
            "days": quiet_days,
            "route": fare.route_id,
            "trip": fare.trip_type,
            "cabin": fare.cabin,
            "depart": fare.depart_date,
            "ret": fare.return_date,
            "price": fare.price_cents,
        },
    ).one()
    return bool(row.sent)


def record_alerts(conn: Connection, user_id: UUID, alerts: list[Alert]) -> None:
    """Plain INSERT: if another run already recorded one, fail (and roll back) before sending."""
    for alert in alerts:
        conn.execute(
            text(
                """
                INSERT INTO alerts_sent (observation_id, user_id, channel, deal_id, limit_watch_id)
                VALUES (:obs, :user, 'email', :deal, :watch)
                """
            ),
            {
                "obs": alert.fare.observation_id,
                "user": user_id,
                "deal": alert.deal.id if alert.deal else None,
                "watch": alert.limit_watch.id if alert.limit_watch else None,
            },
        )


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------
DIGEST_FARE_HOURS = 7 * 24


@dataclass(frozen=True)
class WatchDigest:
    watch: Watch
    best_fare: Fare | None
    median_cents: int | None
    sample_n: int
    google_level: str | None
    google_typical_low_cents: int | None
    google_typical_high_cents: int | None


def best_fare(conn: Connection, watch: Watch, within_hours: int = DIGEST_FARE_HOURS) -> Fare | None:
    fares = latest_per_trip(cheapest_fares(conn, within_hours=within_hours))
    return min((f for f in fares if fits(watch, f)), key=lambda f: f.price_cents, default=None)


def watch_digest(conn: Connection, watch: Watch) -> WatchDigest:
    stats = conn.execute(
        text(
            """
            SELECT sum(n)::int AS n,
                   -- n-weighted average of monthly medians across the watch window
                   round(sum(median_cents::numeric * n) / NULLIF(sum(n), 0))::int AS median
              FROM route_price_stats
             WHERE route_id = :route
               AND trip_type = CAST(:trip AS trip_type)
               AND cabin = CAST(:cabin AS cabin_class)
               AND depart_month BETWEEN date_trunc('month', CAST(:dfrom AS date))::date AND :dto
            """
        ),
        {
            "route": watch.route_id,
            "trip": watch.trip_type,
            "cabin": watch.cabin,
            "dfrom": watch.depart_from,
            "dto": watch.depart_to,
        },
    ).one()
    insight = conn.execute(
        text(
            """
            SELECT level::text AS level, typical_low_cents, typical_high_cents
              FROM route_price_insights
             WHERE route_id = :route
               AND trip_type = CAST(:trip AS trip_type)
               AND depart_date BETWEEN :dfrom AND :dto
             ORDER BY observed_at DESC
             LIMIT 1
            """
        ),
        {
            "route": watch.route_id,
            "trip": watch.trip_type,
            "dfrom": watch.depart_from,
            "dto": watch.depart_to,
        },
    ).one_or_none()
    return WatchDigest(
        watch=watch,
        best_fare=best_fare(conn, watch),
        median_cents=stats.median,
        sample_n=stats.n or 0,
        google_level=insight.level if insight else None,
        google_typical_low_cents=insight.typical_low_cents if insight else None,
        google_typical_high_cents=insight.typical_high_cents if insight else None,
    )
