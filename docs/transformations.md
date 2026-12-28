# Data transformations

Every number the tracker shows passes through three layers. This document lists **every**
transformation between them. If you change a rule in code, change it here in the same commit.

| Layer | Where | What it holds |
|---|---|---|
| **Bronze** (raw) | `raw_responses` | The exact JSON a source returned, the request parameters (credentials removed), HTTP status and a SHA-256 of the payload. Kept 30 days. |
| **Silver** (normalized) | `fare_observations`, `fare_carriers`, `route_price_insights` | One row per priced itinerary, in our units. Each row links to its raw payload (`raw_response_id`) and job run (`search_run_id`). |
| **Gold** (derived) | `route_price_stats`, `deals` | Aggregates and judgements computed from silver. Every derived row stores the inputs it was computed from. |

Code: `src/flighttracker/ingest/mappers.py` (bronze to silver) and the materialized view in
`migrations/sql/0001_initial_up.sql` (silver to gold).

## Global rules

| Rule | Why |
|---|---|
| Money is stored as **integer cents** (`price_cents`), converted with `Decimal` and **round half up**: `$689.50` becomes `68950`, `$100.125` becomes `10013`. | Floats can't represent cents exactly (`0.1 + 0.2 != 0.3`). |
| Currency is stored as given (ISO 4217, uppercased). **Nothing is ever converted.** We request USD from SerpApi. Stats only use `USD` rows. | A silent currency conversion is the easiest way to show a fake "deal". |
| Dates are the **local calendar date at the airport** (`2027-03-05T22:30-07:00` becomes `2027-03-05`, not the UTC date). | That's the date on your ticket. |
| Timestamps (`observed_at`, `fetched_at`) are `timestamptz` stored in UTC, displayed in your time zone. | No ambiguity across DST. |
| Bad items are **rejected and counted, never "fixed"**. Reasons are logged per run (e.g. `price must be positive`, `invalid origin`). | A guessed value is worse than a missing one. |
| Unknown airport/airline codes get a **placeholder** reference row (name = code) so the foreign keys stay strict without dropping data. | Keeps referential integrity; names can be filled later. |

## SerpApi `engine=google_flights` → `fare_observations` + `route_price_insights`

**Freshness: live.** A real Google Flights search made by this tracker at `observed_at`.

| Source field | Our column | Transform |
|---|---|---|
| (our request) `departure_id`, `arrival_id` | `routes.origin/destination` | From the request, because Google prices the whole search. |
| (our request) `outbound_date`, `return_date` | `depart_date`, `return_date` | From the request. |
| `best_flights[]` + `other_flights[]` | one row each | Both lists are stored; "best" is Google's ranking, not ours. |
| `price` | `price_cents` | Dollars to cents. For round trips this is the **round-trip total**. |
| `search_parameters.currency` | `currency` | Uppercased; defaults to `USD` (what we request). |
| `len(flights) - 1` | `stops` | **Outbound itinerary only**: that's what Google lists in the first response. |
| `total_duration` | `duration_min` | Minutes; outbound only. |
| `flights[].flight_number` (`"DL 1234"`) | `fare_carriers` | First token if it's a 2-character airline code; deduplicated, in order. |
| `price_insights.price_level` | `route_price_insights.level` | `low`/`typical`/`high`; any other value becomes NULL (not guessed). |
| `price_insights.typical_price_range` `[a, b]` | `typical_low_cents`, `typical_high_cents` | Dollars to cents, sorted so low ≤ high. |
| `price_insights.lowest_price` | `lowest_price_cents` | Dollars to cents. |

## `route_price_stats` (materialized view)

Per **route × trip type × cabin × departure month**, over observations from the **last 120 days**,
USD only.

1. **De-duplicate first.** For each `(route, trip_type, cabin, depart_date, return_date, UTC
   observation day)` keep only the **cheapest** price. Without this, a date pair checked four times a
   day would count four times and drag the median toward itself.
2. Then compute `n`, `min`, `p10`, `p25`, `median` (continuous percentiles, rounded to the cent),
   `mean`, `stddev` (sample).

The digest's "our typical price" for a watch is the **n-weighted average of the monthly medians**
across the watch's departure window. It is labelled "not reliable yet" while `n < 20`.

Refreshed by `ft maintain` (daily) via `sp_refresh_route_stats()`, which uses
`REFRESH ... CONCURRENTLY` so readers are never blocked.

## Verify job: which dates get a live check

The SerpApi budget is about 8 searches a day, so the choice is explicit:

1. Watches whose route was checked live **least recently** go first (fair sharing).
   A search that returns no flights still counts as a check, so it can't hold up the other routes.
2. For each, a **coverage sample**: the day number times an irrational constant, keeping the
   fractional part, picks the departure date (golden ratio) and the trip length (square root of 2).
   This scatters checks evenly: over a 4-month window, three weeks of daily checks leave no gap longer
   than 7 days and try every length from 7 to 14 nights. Deterministic, no randomness.
   With a **return-by date**, only some (departure, length) pairs fit, so the tracker lists them and
   steps through that list with the golden ratio instead.

Each run does up to 3 searches, with at most 8 a day and 240 a month. GitHub starts only some of the
scheduled runs, so one search per run left most of the free budget unused.

## Historical note: Travelpayouts
Until December 2026 a second source, Travelpayouts, supplied *cached* fares
([ADR 0004](adr/0004-remove-travelpayouts.md)). Its 19 rows are kept as history: `v_fares` labels
them `cached`, and they drop out of `route_price_stats` once they are 120 days old. The digest no
longer shows them.
