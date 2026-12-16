# ADR 0004: Remove Travelpayouts; SerpApi is the only source

**Status:** accepted · 2026-12-15 · amends [ADR 0001](0001-data-sources.md)

## Context
ADR 0001 paired Travelpayouts (free, cached, broad) with SerpApi (live, budgeted). Cached fares were
meant to point the live searches at promising dates. After about four weeks in production:

| | Travelpayouts | SerpApi |
|---|---|---|
| Requests | 1,224 | 59 |
| Fares saved | 19 (last one 2026-12-04) | 598 |
| Live-checked date pairs it had suggested | 1 of 55 | n/a |

Its data comes from other people's Aviasales searches. The likely explanation is that few of them
search our routes this far ahead.

## Decision
Remove the client, mapper, `scan` job, workflow, configuration and the digest's "Cached" row. The
verify job picks dates only by walking through each watch's window, as it already did in nearly
every run.

The database keeps its 19 rows and the `travelpayouts` enum value: the rows are real history, and
Postgres can't drop an enum value without rebuilding the type.

## Consequences
- One less credential and third party; every new price is a live one.
- No source for broad "anywhere" scans. Adding one later means a new client in `sources/`.
- Coverage depends entirely on the SerpApi budget, so scheduled runs that GitHub drops matter more.
