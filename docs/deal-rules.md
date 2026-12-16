# Deal rules

> **Deal tiers and alerts: implemented (rule version `v1`).** Buy/watch/wait and where-to-book are
> still a specification for Phase 2. Every `deals` row stores its `rule_version`, so old deals stay
> explainable after the rules change. Code: `src/flighttracker/analysis/deals.py`.

## Which fare is judged
The **cheapest reasonable itinerary** of each live search: priced in USD, at most 2 stops, and
shorter than 2.5x the route's median duration over the last 120 days. Without the duration check, a
50-hour Tokyo itinerary was once the "best" fare.

## Baseline (v1)
1. **Our own median** (`route_price_stats`) when that route and departure month has at least 20
   de-duplicated observations.
2. Otherwise the **low end of Google's typical range** for that search.
3. With neither, nothing is called a deal.

`baseline_source` and `baseline_cents` record which one was used.

*Why the low end and not the middle:* Google's range can be very wide. Geneva's was $1,150 to
$4,400, so comparing to the midpoint made all 9 Geneva searches in the first month look like mistake
fares, including one at $1,162 that Google itself rated typical.

## Tiers (v1)
| Tier | Below our median | Below Google's low end | First month (60 searches) | Email |
|---|---|---|---|---|
| good | 20% | 10% | 14 | daily digest |
| great | 35% | 25% | 4 | instant, and digest |
| mistake | 55% | 45% | 0 | instant, and digest |

- A price exactly on a threshold counts.
- **Mistake fares are searched twice.** The second search skips SerpApi's cache and its price is the
  one that's judged. If it returns nothing or fails, the fare is reported as *great*, with a note
  that it couldn't be confirmed.
- The z-score is stored for context and **never sets a tier**. Tokyo prices are so steady that a
  routine $120 dip is more than 3 standard deviations.
- "Cheaper than most prices we've seen" (p25/p10) isn't a rule either: by definition a quarter of all
  prices pass it.

Every deal stores a plain-English `explanation`, for example:
> $660 round trip SLC to ZRH, May 10 to 20, 2027: 32% below the low end of Google's typical range
> ($980 to $1,350).

## Instant alerts
Sent by `ft alert` after every price check, one email per person, for fares from the last 24 hours
that fit one of their watches and are **great**, **mistake**, or **at or under the watch's price
limit** (`ft watch limit`).

- **No repeats:** a trip (route, dates, cabin) alerted in the last 7 days is skipped unless it's now
  at least 5% cheaper.
- **Only the newest price counts:** if a later search found the trip more expensive, the older price
  isn't sent.
- **Retries:** the alert is recorded in the same transaction as the send, so a failed email is tried
  again on the next run, with an idempotency key so Resend can't deliver it twice.

## Buy / Watch / Wait (Phase 2, a heuristic, not a prediction)
Signals, all shown in the email:
1. Google `price_level` (low / typical / high).
2. Our percentile for this route/month.
3. Days to departure vs. the typical booking window (domestic ≈ 21–90 days, international
   ≈ 60–180 days).
4. 14-day trend of daily minimums.

**BUY** = low level or ≤ p25, inside or past the window. **WAIT** = high level and well before the
window. **WATCH** = everything else.

## Where to book (Phase 2)
From SerpApi booking options (costs an extra search, so only for good+ deals):
- Book **direct with the airline** if it's within $15 or 5% of the cheapest option: free 24-hour
  cancellation (US DOT rule for US-touching flights booked ≥ 7 days out), and easier changes and
  rebooking when flights are disrupted.
- Otherwise the cheapest **well-known OTA**; flag unknown sellers.
- Mistake fares: book fast, ideally direct; don't book anything non-refundable (hotels etc.) until
  the ticket is issued, because airlines sometimes cancel mistake fares.
