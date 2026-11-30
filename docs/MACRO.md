# Macro calendar & event risk (Stage 9)

Scheduled macroeconomic events from **verified official sources**, stored with their history, classified by
**deterministic rules** and turned into **explainable event-risk windows**. No AI, no signals, no price
prediction: risk describes how much scheduled attention an event carries around a moment, and the direction of
any move is always `unknown`. The system never trades.

```bash
alembic upgrade head                                   # migration 0007 creates the macro tables
export AFA_MACRO_ENABLED=true                          # collection is off by default
python -m app.macro fetch                              # both verified sources, once
python -m app.macro sources                            # sources, terms, collection state, health, blockers
python -m app.macro upcoming --hours 168               # medium+ importance events in the next 7 days
python -m app.macro risk                               # event risk now (versioned contract)
python -m app.macro events --start 2026-12-01T00:00:00Z --end 2027-01-01T00:00:00Z --importance high,critical
python -m app.macro summary --days 7
curl 'http://127.0.0.1:8000/macro/risk?as_of=2026-11-30T22:00:00Z'
curl 'http://127.0.0.1:8000/macro/upcoming?hours=720&min_importance=high'
```

## Sources

Verified on 2026-11-30 from the build environment (generic User-Agent, no keys, no allowlist change):

| id | Source | Poll floor | What it gives | Terms / evidence |
|---|---|---|---|---|
| `fed_calendar` | `GET https://www.federalreserve.gov/json/calendar.json` (UTF-8 JSON with a byte-order mark, ~0.55 MB) | 3600 s | the Board's own calendar: FOMC meetings, press conferences and minutes, Beige Book, the Board's statistical releases (H.15, H.4.1, G.17, ...), speeches, testimony, holidays - date, local time, description, location | "information on Board's website is in the public domain and may be copied and distributed without permission"; no `robots.txt` (404); ETag and Last-Modified honoured (304) |
| `fed_rate_decisions` | `GET https://www.federalreserve.gov/monetarypolicy/openmarket.htm` | 3600 s | every CHANGE of the FOMC target range (date, increase / decrease in basis points, new level) | as above; Last-Modified honoured (304) |

**Times are US Eastern.** The calendar gives local times ("2:00 p.m.") without a zone; the Board's own
announcements in the same file read "The FOMC statement will be released as scheduled at 2 p.m. EST" for
meetings listed at "2:00 p.m.". Times are converted with the IANA database (`America/New_York`, the `tzdata`
package where the OS has none), so EST / EDT changes are exact.

**The rate page lists EFFECTIVE dates** - the day after the decision. The 2025-09-17 decision is listed as
"September 18", the 2026-09-16 one as "September 17", and the page notes that the March 2020 action "was
corrected from March 3, 2020, to March 4, 2020". A change is therefore attached to the FOMC meeting of the day
BEFORE its listed date.

**Not available** (reported by `GET /macro/sources` under `unavailable_sources`; never worked around):

| Publisher | Releases | Blocker |
|---|---|---|
| U.S. Bureau of Labor Statistics | CPI, PPI, Employment Situation | every bls.gov URL answers HTTP 403 "bot activity that doesn't conform to BLS usage policy is prohibited" |
| U.S. Bureau of Economic Analysis | GDP, PCE | host not allowed by this environment's network policy; the API needs a key |
| U.S. Department of Labor | jobless claims | host not allowed by this environment's network policy |
| FRED (St. Louis Fed) | release calendars | host not allowed; the API needs a key |
| Institute for Supply Management | ISM manufacturing / services | proprietary data and terms |
| (any) | consensus forecasts | no free official source: `forecast` is always null |

Taxonomy rules for these releases exist (below), so a future verified source classifies consistently; today
they never match. Enabling one requires verifying its access and terms first and, where a host is not allowed,
an explicit approval of the network allowlist.

## Collection

`python -m app.macro fetch` runs once; `run --interval 3600 [--duration S]` repeats in the foreground under a
single-instance lock (`afa-macro-collector`; a PostgreSQL advisory lock, in-process on SQLite) until the duration
elapses or Ctrl+C / SIGTERM. Nothing is scheduled and nothing starts on import. Both need
`AFA_MACRO_ENABLED=true`; every other command only reads the database.

Per source, in isolation (a failing source never stops the other):
* skipped while backed off or polled less than its floor ago (max(source floor, `AFA_MACRO_MIN_POLL_SECONDS`));
* conditional GET through the shared feed fetcher (stored ETag / Last-Modified; 304 = unchanged), redirects not
  followed, the response size capped, the content type checked per source (`json` / `html`), at most
  `AFA_MACRO_REQUESTS_PER_MINUTE_PER_HOST`, bounded retries with backoff (TIMEOUT, NETWORK, 5xx, 429 with a
  short Retry-After only);
* the calendar is parsed, normalised and ingested; new events are classified; the rate page's changes are
  attached. Calendars always run before value sources, so one run attaches values to the events it just stored.

The run has a request budget (`AFA_MACRO_REQUEST_BUDGET_PER_RUN`) and a job timeout
(`AFA_MACRO_JOB_TIMEOUT_SECONDS`, honoured by every attempt and retry sleep).

## Normalisation and identity

* Each calendar row has a month and one or more days ("1, 8, 15, 22, 29" for a weekly release): one event per
  day. Rows without a month (569 undated legacy rows in the live file), with an impossible day or time or
  without a title are counted under `invalid` by reason and skipped; a row repeated verbatim is one event.
* Text: HTML entities decoded once, markup dropped from descriptions, whitespace collapsed; separator variants
  ("Speech--Chair ...", "Speech -- ...", "CP- Commercial Paper") become " - ".
* Canonical name: statistical releases by their code (`H.4.1 - Factors Affecting Reserve Balances` also for the
  misspelt "Rerserve" row; "Commercial Paper" without a code is `CP`); `FOMC Meeting` / `FOMC Press Conference` /
  `FOMC Minutes` whatever their capitalisation; remarks as "<format> - <role> <name>" with the role normalised
  ("Chairman" -> "Chair", "Vice Chairman for Supervision" -> "Vice Chair for Supervision").
* Identity: `event_key = US|<key name>|<local date>|<ordinal>` - the key name is the release code or the
  lower-cased canonical name; the ordinal numbers same-name entries of one day in time order (normally 1). A time
  change on the same day is a REVISION of the event; a move to another day is a NEW event and the old one is
  reported unlisted - the source has no identifier that would link them.
* Time: `scheduled_at` is UTC; `scheduled_local` keeps the source's local wall time ("2026-12-09T14:00") and
  `original_timezone` the zone. A row without a time (holidays, G.20) is anchored at local midnight with
  `time_known=false` and its "during" phase covers the whole local day - the time is never guessed.
* Status text: only an explicit word in the TITLE ("Cancelled", "Postponed") is read; descriptions are never
  mined (a speech called "...how has the world economy changed?" is not a status).

## Storage (migration 0007, additive)

| Table | Holds |
|---|---|
| `macro_events` | `event_key` (unique), canonical `name`, `country`, `source`, `original_timezone`, `local_date`, `first_seen_at`, `last_seen_at`, `current_revision`, `source_meta` (Fed type, release code, speaker role, link) - fixed at first sight |
| `macro_event_revisions` | one row per change: `revision`, `seen_at`, `changed_by` (source), `title`, `description`, `location`, `scheduled_at`, `scheduled_local`, `time_known`, `listed`, `source_status`, `forecast`, `previous`, `actual`, `unit`, `change_bp`, `values_source`, `content_hash` |
| `macro_event_analyses` | one per (event, rules version): `canonical_name`, `category`, `importance`, `btc_relevance`, `evidence` (rule, basis, market-wide flag), `analyzed_at` |
| `macro_source_state` | per source: attempts, successes, status, HTTP status, error, consecutive failures, back-off, ETag, Last-Modified, items seen |

Revisions merge two field sets: the calendar owns title, description, location, time, `listed` and status; the
rate page owns the values. Each source writes a new revision only when ITS fields change and carries the other
set over, so nothing is overwritten and the full history stays. **Unlisting:** a FUTURE event that a successful
calendar response no longer lists gets a revision with `listed=false` (status `unknown`), unless that response
lists fewer than `AFA_MACRO_UNLIST_MIN_FRACTION` of the future events currently listed - a truncated response
cannot unlist the calendar. A key that reappears is listed again. **Values:** a target range change sets
`actual` (new level, e.g. `3.75-4.00`), `previous` (the level before), `change_bp` (+25 / -25; `null` for the
December 2008 "75-100" range) and `unit` ("percent (federal funds target range)"). A meeting that held rates
keeps `actual = null`: the page lists changes only and a hold is never inferred. Changes without a matching
meeting (unscheduled actions such as March 2020, and 2023-2024, which the live calendar does not date) are
reported as `unmatched`, never forced.

## Knowledge time and `as_of`

Every read is "as known at `as_of`": an event counts only if first seen by then; of its revisions only those
seen by then (the newest is current); of its analyses only those computed by then. The time window filters on
the scheduled time KNOWN at `as_of`. Status, phase and risk are computed from `as_of`. A past `as_of` therefore
never sees a later reschedule, a later value or a later event, and its answer does not change when more is
collected. `last_seen_at` is not shown per event (it is the current latest sighting, which a past `as_of` must
not reveal); collection freshness is in `/macro/sources`.

## Taxonomy (rules version `macro-rules-1`)

First matching rule wins; the evidence names the rule and its basis. Categories: `inflation`, `employment`,
`monetary_policy`, `growth`, `manufacturing`, `consumer_activity`, `government_fiscal`, `other`.

| Rule | Matches | Category | Importance | Market-wide |
|---|---|---|---|---|
| `fomc_meeting` | FOMC Meeting (statement and decision) | monetary_policy | critical | yes |
| `fomc_press_conference`, `fomc_minutes` | FOMC press conference / minutes | monetary_policy | high | yes |
| `chair_remarks` | speech, discussion or testimony by the Chair | monetary_policy | high | yes |
| `vice_chair_remarks`, `vice_chair_supervision_remarks`, `governor_remarks` | remarks by other Board members | monetary_policy | medium | no |
| `beige_book`, `monetary_policy_report` | Beige Book, Monetary Policy Report | monetary_policy | medium | no |
| `release_h41`, `release_h15`, `release_h3`, `release_h6` | balance sheet, rates, reserves, money stock | monetary_policy | low | no |
| `release_g17` | industrial production and capacity utilization | manufacturing | medium | no |
| `release_g19` | consumer credit | consumer_activity | low | no |
| `sloos` | Senior Loan Officer survey | other | medium | no |
| `cpi`, `employment_situation` | (no source yet) | inflation / employment | critical | yes |
| `pce`, `gdp` / `ppi` | (no source yet) | inflation / growth | high | yes / no |
| `jobless_claims`, `ism_manufacturing`, `retail_sales` | (no source yet) | employment / manufacturing / consumer_activity | medium | no |
| `treasury_statement` | (no source yet) | government_fiscal | low | no |
| `holiday` | federal holidays (the Fed is closed) | other | low | no |
| `default` | everything else (CP, H.8, H.10, G.5, G.20, Z.1, conferences, staff testimony, ...) | other | low | no |

BTC relevance is a category weight in percent: monetary_policy 100, inflation 90, employment 80, growth 60,
manufacturing / consumer_activity / government_fiscal 50, other 20. Importance and relevance are fixed editorial
judgements of how much attention an event type usually draws - not measured from price reactions.

## Event risk (risk rules `macro-risk-1`)

**Windows** (minutes, `before,during,after`) around the scheduled time T, half-open:
pre `[T-before, T)`, during `[T, T+during)`, post `[T+during, T+during+after)`.

| Importance | Default window | Setting |
|---|---|---|
| critical | 240, 60, 240 | `AFA_MACRO_WINDOW_CRITICAL` |
| high | 120, 30, 180 | `AFA_MACRO_WINDOW_HIGH` |
| medium | 60, 15, 60 | `AFA_MACRO_WINDOW_MEDIUM` |
| low | 15, 5, 15 | `AFA_MACRO_WINDOW_LOW` |
| `FOMC Meeting` (override) | 1440, 120, 720 | `AFA_MACRO_WINDOW_OVERRIDES` (JSON map of canonical name -> window) |

A date-only event's "during" covers at least its whole local day (1380 / 1440 / 1500 minutes across DST changes).

**Status** at `as_of` (first match): `cancelled` (title says so); `unknown` (no longer listed - moved or
dropped, the source does not say which); `delayed` (title says postponed, or still ahead and now scheduled later
than first seen); `upcoming` (still ahead); `unknown` (a date-only event on its own day); `released` (the time
has passed - publication itself is not verified unless values are attached, which the basis then says).

**Scores** (integers 0-100, every component returned):
* `market_risk = round(importance_base x phase_weight x status_factor)` - importance_base critical 100, high 75,
  medium 50, low 20; phase_weight pre 0.6, during 1.0, post 0.4, outside 0; status_factor 0 when cancelled or
  unlisted, else 1;
* `crypto_volatility_risk = round(market_risk x btc_relevance / 100)`;
* levels: 0 `none`, 1-24 `low`, 25-49 `elevated`, 50-74 `high`, 75+ `critical`.

The aggregate is the MAXIMUM over events (overlapping events are not summed): `market_wide_risk` over the
events the taxonomy marks market-wide, `crypto_volatility_risk` over all events, each with its contributors.
**Direction** is always `{"direction": "unknown", "basis": "no validated rule maps a scheduled macro event to a
price direction; none is inferred"}` - no event is labelled bullish or bearish. These are editorial weights
of scheduled attention, not measured volatility, not probabilities and not forecasts.

## API

All `GET`, read-only, `/macro`. Errors use the derivatives envelope `{"error": {"category", "message"}}`: 422
`invalid_parameter` / `invalid_as_of`, 404 `not_found` (an event not known at `as_of`), 503
`database_not_configured` / `database_error`; values outside a numeric bound get FastAPI's own 422. `as_of`
needs a timezone, defaults to now and may not be in the future.

| Route | Parameters (default) |
|---|---|
| `/macro/events` | `start` (as_of - 7 days), `end` (as_of + 30 days; window at most 366 days, on scheduled time); `category`, `country` (`US`), `importance`, `status` (comma-separated); `limit` (100, 1..500); `offset` (0, 0..10000); `as_of` |
| `/macro/events/{event_id}` | `as_of`: the event with its revisions known at `as_of` |
| `/macro/upcoming` | `hours` (168, 1..2160), `min_importance` (`medium`), `category`, `country`, `limit`, `offset`, `as_of`: events with status `upcoming` / `delayed` in `[as_of, as_of + hours)`, soonest first |
| `/macro/risk` | `as_of`: the risk contract below |
| `/macro/summary` | `days` (7, 1..90), `as_of`: counts ahead by category / importance / status, high-impact events ahead, releases of the last 24 h with values, the risk headline, the next high-impact event, coverage |
| `/macro/sources` | the registry with terms and attribution, current collection state and health (`OK` = last success within 3 minimum poll intervals, `STALE`, `FAILING`, `BACKED_OFF`, `NO_DATA`, `DISABLED`), the unavailable sources and the fixed vocabularies |

List responses: `{as_of, window, filters, offset, limit, count, total_matching, next_offset, events, attribution,
meaning, limitations}`, sorted by scheduled time then id; with a fixed `as_of` paging is stable. An event:
`{id, event_key, name, title, country, source{id, publisher, name, attribution}, category, importance,
btc_relevance, market_wide, scheduled_at, scheduled_local, original_timezone, local_date, time_known, status,
status_basis, listed, source_status, values{forecast, previous, actual, unit, change_bp, values_source},
description, location, link, first_seen_at, revision, revisions_known, revision_seen_at, revision_changed_by,
analysis{rules_version, analyzed_at, rule, basis, evidence}, risk{minutes_until, phase, window{before_minutes,
during_minutes, after_minutes, basis, date_only_covers_local_day, pre_start, start, during_end, post_end},
market_risk, market_risk_level, crypto_volatility_risk, crypto_volatility_risk_level, market_wide, components,
direction}}`.

### The risk contract (`contract_version` 1)

`GET /macro/risk` is the interface prepared for later stages (Stage 10 AI analyst, Stage 11 signals). Its keys
are fixed for `contract_version` 1: `contract_version, as_of, rules_version, risk_rules_version,
market_wide_risk{score, level, basis, contributors[]}, crypto_volatility_risk{...}, direction, active_events[]
(every event in a pre / during / post phase with its full risk), next_high_impact_event (high / critical,
upcoming or delayed, within 30 days), coverage{events_known, first_seen_at, latest_change_seen_at, horizon_end,
status, basis}, windows{defaults, overrides}, meaning, limitations`. `coverage.status` tells a consumer whether a
zero means "calm" or "unknown": `NO_DATA` (nothing known at `as_of`), `HORIZON_SHORT` (the known calendar ends
within 7 days), `OK`. A consumer must treat this as context, never as an order or a direction; no AI, signal,
Telegram or execution exists in this stage.

## CLI

| Command | Does |
|---|---|
| `fetch [--sources a,b]` | one collection run; JSON report per source |
| `run --interval 3600 [--duration S] [--sources a,b]` | foreground loop, single instance; JSON summary at the end |
| `events [--start] [--end] [--category] [--country] [--importance] [--status] [--rows 100] [--offset 0] [--as-of]` | `/macro/events` JSON |
| `event ID [--as-of]` | `/macro/events/{event_id}` JSON |
| `upcoming [--hours 168] [--min-importance medium] [--category] [--country] [--rows] [--offset] [--as-of]` | `/macro/upcoming` JSON |
| `risk [--as-of]` | `/macro/risk` JSON |
| `summary [--days 7] [--as-of]` | `/macro/summary` JSON |
| `sources` | `/macro/sources` JSON |
| `analyze` | classifies stored events that lack an analysis under the current rules |

The JSON is identical to the API's for the same parameters and `as_of` (tested, and checked against the running
API on live data). Exit codes: 0 ok; 1 a source failed (`fetch` / `run`) or another collector holds the lock; 2
invalid arguments, an unknown event or `AFA_DATABASE_URL` not set; 3 collection disabled. Only `fetch` and `run`
make network requests.

## Configuration (`AFA_MACRO_*`)

| Variable | Default | Meaning |
|---|---|---|
| `ENABLED` | false | gates collection only (`fetch`, `run`); reads always work |
| `SOURCES` | `fed_calendar,fed_rate_decisions` | ids from the source table |
| `USER_AGENT` | `afa-macro/1.0` | 1..120 printable characters, no e-mail address |
| `REQUEST_TIMEOUT_SECONDS` | 15 | 1..120 |
| `MAX_RESPONSE_BYTES` | 5000000 | 100000..50000000 |
| `REQUESTS_PER_MINUTE_PER_HOST` | 6 | 1..60 |
| `MIN_POLL_SECONDS` | 3600 | 300..86400; a source's floor may be higher |
| `MAX_RETRIES` | 2 | 0..5 |
| `REQUEST_BUDGET_PER_RUN` | 10 | 1..100 |
| `JOB_TIMEOUT_SECONDS` | 120 | 10..3600 |
| `MAX_CONSECUTIVE_FAILURES` | 3 | 1..100, then back-off |
| `FAILURE_BACKOFF_SECONDS` | 3600 | 60..86400 |
| `UNLIST_MIN_FRACTION` | 0.5 | 0..1, the unlisting guard |
| `WINDOW_CRITICAL` / `_HIGH` / `_MEDIUM` / `_LOW` | see the window table | `before,during,after` minutes, each 0..10080, during >= 1 |
| `WINDOW_OVERRIDES` | `{"FOMC Meeting": "1440,120,720"}` | JSON map of canonical name -> window |
| `MAX_QUERY_ITEMS` | 20000 | events one read may examine (100..200000) |
| `RETENTION_DAYS` | 0 | reserved; only 0 (no deletion is implemented) |

## Failure modes

| Situation | Behaviour |
|---|---|
| 403 / 451 / 418 | reported (`access_denied` / `regional_restriction` / `ip_banned`), not retried; the other source continues |
| 429 | retried if `Retry-After` <= 30 s, otherwise reported and the source backed off for that long |
| 5xx, timeout, network error | retried with backoff, then reported; back-off after repeated failures |
| oversized response, wrong content type, not JSON / no rate table | `malformed_response`; nothing from it is stored |
| a redirect | `http_error` "redirect not followed" |
| invalid rows | counted under `invalid` by reason, skipped |
| a truncated calendar | unlisting skipped and reported (`unlisting_skipped`) |
| budget or job timeout reached | remaining sources `not_attempted` / run `stopped` |
| no database / missing tables | CLI exit 2 / API 503 |

## Integration

Macro is an **independent** component with its own router, tables and settings. The Stage 7.5 derivatives
routes and the overview contract (`OVERVIEW_KEYS`, its five components) and the derivatives analytics are
unchanged; the news component is unchanged except that the shared feed fetcher accepts a per-call list of
content types (its default is still XML). A client can read `/derivatives/overview/okx/{symbol}?as_of=T`,
`/news/instrument/okx/{symbol}/summary?as_of=T` and `/macro/risk?as_of=T` for the same instant.

## Limitations

* Only the Federal Reserve Board's calendar and FOMC target range changes: no CPI, PPI, PCE, employment, GDP,
  claims or ISM (see "Not available"), no non-US calendars, no consensus forecasts.
* Values exist only for FOMC meetings that changed the target range; holds stay `null`.
* The live calendar has no dated entries for 2023-2024; events exist only for periods in which the collector ran,
  and `as_of` reflects this bot's first sight.
* A move to another day appears as a new event plus an unlisted one; the source does not link them.
* Importance, relevance, windows and weights are editorial rules, not estimates from market data; the risk is a
  measure of scheduled attention, not of realised volatility.

**Live check (2026-11-30, temporary SQLite, the two verified sources).** `alembic upgrade head` (0007), then
`python -m app.macro fetch`: both sources `ok` in 2 requests. The calendar: 7122 entries, 7122 events stored and
classified, 570 rows skipped (569 without a month, 1 empty). The rate page: 60 changes, 21 attached to FOMC
meetings (e.g. 2025-09-17 4.25-4.50 -> 4.00-4.25, -25 bp; 2025-10-29 and 2025-12-10 -25 bp each), 39 unmatched
(before the calendar's dated range, the unscheduled March 2020 actions and 2023-2024). A second `fetch` sent no
request (`skipped_poll_interval`, next allowed after 3600 s); with the poll time moved back on the scratch database,
both sources answered **304** to the conditional GET and nothing changed. At `as_of` 2026-11-30T22:19:09Z: 65
events in the next 30 days (1 critical, 2 high, 2 medium, 60 low), the next high-impact event the FOMC meeting of
2026-12-09 14:00 EST (19:00 UTC), coverage `OK`, market-wide risk 0 and crypto volatility risk 4 (G.20, a
date-only release `unknown` on its day). `events`, `upcoming`, `risk`, `summary` and `event` printed exactly the
JSON of the running API for that `as_of`; an `as_of` a minute before the first fetch returned no events (no
look-ahead); `/derivatives/overview` kept its 10 keys.
