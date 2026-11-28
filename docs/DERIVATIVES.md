# Derivatives data (Stage 7)

Public, read-only derivatives market data: funding rates, open interest, long/short ratios and
liquidations. No API keys, no orders, no signals.

**Stage 7.0** added the time model, units, tables, repository, freshness and settings.
**Stage 7.1** added the funding-rate collector, **Stage 7.2** the open-interest collector (both
below). Long/short (7.3) and liquidations (7.4) are not implemented yet. Nothing is scheduled; collection is manual and disabled
by default (`AFA_DERIVATIVES_ENABLED=false`).

## Stage 7.1 - funding-rate collector (OKX)

One-shot, manual, public data only (no keys). `AFA_DERIVATIVES_ENABLED=true` is required for the
two collecting commands; nothing is scheduled and nothing runs on import.

```bash
python -m app.derivatives funding-current [--symbols BTC-USDT-SWAP,ETH-USDT-SWAP]   # estimates
python -m app.derivatives funding-history --symbols BTC-USDT-SWAP --days 7          # settled history
python -m app.derivatives funding-history --symbols BTC-USDT-SWAP --start 2026-11-01T00:00:00Z --end 2026-11-08T00:00:00Z
python -m app.derivatives funding-latest --symbols BTC-USDT-SWAP [--kind settled|estimate] [--days 7] [--rows 5]
python -m app.derivatives funding-status --symbols BTC-USDT-SWAP                    # config + freshness
curl 'http://127.0.0.1:8000/derivatives/funding/okx/BTC-USDT-SWAP?kind=settled&days=7'   # read-only API
```

| Path | OKX endpoint | Requests | Stored as |
|---|---|---|---|
| current | `GET /api/v5/public/instruments?instType=SWAP`, `GET /api/v5/market/tickers?instType=SWAP` (only without `--symbols`), `GET /api/v5/public/funding-rate?instId=ANY` | 2-3 per run, any number of instruments | `kind=estimate`: the exchange's PREDICTED rate for the next settlement (`fundingRate`), `funding_time` = that settlement, event/available = exchange `ts` |
| history | `GET /api/v5/public/funding-rate-history?instId=..&after=..&limit=400` (newest first, `after` exclusive; OKX keeps ~3 months) | >= 1 per instrument (400 settlements per page) | `kind=settled`: `rate` = `fundingRate`, `realized_rate` = `realizedRate` (actually applied); event = `funding_time`, available = `funding_time` + finality grace |

* Instruments: active USDT-margined crypto perpetuals from the live instrument list (inverse,
  equity/commodity swaps and X-Perps in the `ANY` response are ignored). Without `--symbols`, the
  most liquid up to `AFA_DERIVATIVES_MAX_SYMBOLS` (24h tickers; alphabetical if tickers fail).
* Intervals come from the exchange's timestamps and are never assumed: estimate =
  `fundingTime - prevFundingTime`; settled = this settlement - the previous one (the history fetch
  always includes one settlement older than the range); unknown -> `NULL`. OKX uses 8 h, 4 h, 2 h
  and 1 h (verified live 2026-11-28: BLUR-USDT-SWAP went 4 h -> 2 h -> 1 h).
* Settled rates come only from the history endpoint. A settlement younger than
  `funding_time + AFA_DERIVATIVES_INTERVAL_FINALITY_GRACE_SECONDS` is skipped and stored by a later
  run. `settFundingRate` / `nextFundingRate` of the current view are not stored.
* An estimate is stored at most once per `AFA_DERIVATIVES_SNAPSHOT_MIN_INTERVAL_SECONDS` per instrument.
* Limits per run: request budget (`REQUEST_BUDGET_PER_CYCLE` for current, `BACKFILL_MAX_REQUESTS`
  shared by all instruments of a backfill), `HISTORY_MAX_DAYS`, a circuit breaker
  (`MAX_CONSECUTIVE_FAILURES`; a regional block / IP ban stops at once) and `JOB_TIMEOUT_SECONDS`
  (cooperative cancellation of the shared HTTP layer). Requests are sequential, through the shared
  adapter (rate limiter, retries with backoff, request timeout).
* Validation: one malformed row of the `ANY` response is reported and skipped, the others are
  kept; a missing value is never stored as 0; a rate that does not fit NUMERIC(38, 18) exactly is
  rejected on its own. Each instrument's rows are saved atomically (idempotent; settled rows are
  immutable - a different value is reported as a conflict).
* Statistics (`funding_analytics.py`, shown by `funding-latest` and the API): latest value, change
  from the previous point (`comparable=false` when intervals differ), raw min / max / mean only when
  all intervals are equal and known, otherwise 8-hour-equivalent (`rate x 8 h / interval`, simple
  scaling) min / max / mean / sample standard deviation and statistical extremes (|z| >= 3, at least
  10 points). Settled statistics use `realized_rate`. Descriptive only - no signal, no forecast.
* Freshness: estimates are STALE after `AFA_DERIVATIVES_FRESHNESS_FUNDING_SECONDS`; settled series
  after their own interval plus that threshold.

## Stage 7.2 - open-interest collector (OKX)

One-shot, manual, public data only (no keys); `AFA_DERIVATIVES_ENABLED=true` is required for the two
collecting commands. Nothing is scheduled and nothing runs on import.

```bash
python -m app.derivatives oi-current [--symbols BTC-USDT-SWAP,ETH-USDT-SWAP]          # current snapshots
python -m app.derivatives oi-backfill --symbols BTC-USDT-SWAP --period 1H --days 2    # exchange bars
python -m app.derivatives oi-backfill --symbols BTC-USDT-SWAP --period 1Dutc --start 2026-11-01T00:00:00Z [--end ISO]
python -m app.derivatives oi-latest --symbols BTC-USDT-SWAP [--timeframe snapshot|1H|1D|...]
python -m app.derivatives oi-history --symbols BTC-USDT-SWAP --timeframe 1H [--days 7] [--rows 20] [--units contracts,coin,usd]
python -m app.derivatives oi-analytics --symbols BTC-USDT-SWAP --timeframe 1H [--days 7] [--units ...] [--zscore 3]
python -m app.derivatives oi-status --symbols BTC-USDT-SWAP [--timeframes snapshot,1H,1D]   # freshness
curl 'http://127.0.0.1:8000/derivatives/open-interest/okx/BTC-USDT-SWAP?timeframe=1H&days=2&units=contracts,usd'
```

API `GET /derivatives/open-interest/{exchange}/{symbol}` (read-only): `timeframe` (`snapshot` or a
bar size below), `days` (1..1500), `as_of` (with a timezone, not in the future; default now),
`units` (subset of `contracts,coin,usd`), `limit` (1..2000 rows), `zscore` (> 0), and
`include_provisional` (default false). Decimals are exact strings and times are UTC. A row is
returned only when it was available at `as_of` (no lookahead). 422 for invalid input, 503 without a
database.

| Path | OKX endpoint | Requests | Stored as |
|---|---|---|---|
| current | `GET /api/v5/public/instruments?instType=SWAP`, `GET /api/v5/market/tickers?instType=SWAP` (only without `--symbols`), `GET /api/v5/public/open-interest?instType=SWAP` (all SWAPs in one response; limit 20 req / 2 s) | 2-3 per run, any number of instruments | snapshot: `source=okx_rest_open_interest`, `period_seconds=0`, event = available = the exchange `ts` |
| history | `GET /api/v5/rubik/stat/contracts/open-interest-history?instId=..&period=..&end=..&limit=100` (rows `[ts, oi, oiCcy, oiUsd]`, newest first; `end` exclusive; max 100 rows; the latest 1,440 bars per period; limit 10 req / 2 s) | >= 1 per instrument and period (100 bars per page) + 1 instrument list | bar: `source=okx_rubik_oi_<period>`, `period_seconds`, period_start = `ts`, period_end = start + period |

Bar sizes (`period`): `5m 15m 30m 1H 2H 4H` and, aligned to UTC+8 (the 1D bar starts at 16:00 UTC),
`6H 12H 1D 2D 3D 5D 1W`, or aligned to UTC `6Hutc 12Hutc 1Dutc 2Dutc 3Dutc 5Dutc 1Wutc`. Each
period is its own series (own source); `1D` and `1Dutc` are never mixed. `1M` and `3M` are
documented by OKX but not supported here: calendar months have no fixed length. An unknown period
is refused before any request; OKX itself answers `51000 Parameter period error`. Depth (verified
2026-11-28): at most 1,440 bars per period (5m: 5 days, 1H: 60 days, 1D: ~4 years); documented
start 2024-01-01 for 1D, early February 2024 for the others. A backfill start older than
`AFA_DERIVATIVES_HISTORY_MAX_DAYS` or the 1,440-bar window is moved forward, and the report says so
(`history_limit_note`).

**Units are never mixed or converted into each other:**

| Column | OKX field | Unit | Currency |
|---|---|---|---|
| `oi_contracts` | `oi` | CONTRACTS | - |
| `oi_coin` | `oiCcy` | COIN | the contract's base coin, only for linear contracts whose `ctValCcy` is the base coin; otherwise not stored (`coin_unit_withheld`) |
| `oi_usd` | `oiUsd` | USD_NOTIONAL | `USD`: the exchange's own value, stored as published (it also moves with the price) |

A missing field stays `NULL` (never 0). A record with no value at all, a negative value, or a value
that does not fit NUMERIC(38, 18) exactly is rejected on its own. Calculated values are never
stored. The run report contains a labelled consistency check, `calculated_coin = oi x ctVal x ctMult`,
with ctVal/ctMult/ctValCcy taken from the live instrument list, plus
`deviation_percent = (calculated - oiCcy) / oiCcy x 100`. If the contract metadata are missing, no
check is computed.

* Instruments: active USDT-margined crypto perpetuals only. Inverse (`BTC-USD-SWAP`) and
  equity/commodity swaps are reported as `not_eligible`. A selected instrument that is absent from
  the response is reported as `missing`.
* Finality (verified 2026-11-28): the newest bar is still open and already holds the latest value.
  A bar is final only once it was received at least the finality grace
  (`AFA_DERIVATIVES_INTERVAL_FINALITY_GRACE_SECONDS`) after its end. Only then is it available from
  its `period_end`. A bar received earlier is stored as provisional (available from `received_at`).
  It is hidden from reads and analytics unless asked for, and a later run replaces it with the final
  bar (`updated`). Final bars are immutable: a different value is a `conflict`, not written.
* Limits: as Stage 7.1 (shared `app/derivatives/collecting.py`). These are the request budget, a
  shared backfill budget for all instruments, the circuit breaker, the job timeout (CancelToken) and
  the shared adapter (rate limiter, retries with backoff, request timeout). Paging stops when the
  oldest bar of a page is at or before `start`, or the page is empty
  (`reached_history_start`). A page that is not older than its cursor is an error, so a misbehaving
  cursor cannot loop forever. Each instrument's rows are saved atomically and idempotently. A
  snapshot is stored at most once per `AFA_DERIVATIVES_SNAPSHOT_MIN_INTERVAL_SECONDS`.

Analytics (`open_interest_analytics.py`; one series, each unit separately, final rows only):

* `change(a -> b)`: `absolute = b - a`; `percent = (b - a) / a x 100`, only when `a > 0`, else `null`.
* `change_from_previous`: the last two points. `regular` is true when their spacing equals the bar
  period. `change_over_window`: the first to the last point of the selected window.
* `min`, `max` (with their times) and `mean = sum / n`. Different coin currencies are never combined
  (`MIXED_CURRENCY`).
* `missing_bars`: `expected = (last_start - first_start) / period + 1`,
  `missing = expected - present`, and the first missing bar starts.
* `dynamics`: the number of up / down / flat steps between consecutive bars exactly one period apart.
  Gaps are never bridged.
* Anomalies: steps with `|z| >= zscore` (default 3), where `z = (step% - mean) / sample stdev` over
  the window's steps. They need at least 10 steps and a non-zero spread. Snapshot series (irregular
  spacing) get none.
* Freshness: snapshots are STALE after `AFA_DERIVATIVES_FRESHNESS_OPEN_INTEREST_SECONDS`. Bar series
  are STALE after that threshold plus one period plus the finality grace.
* Division-based values carry 50 significant digits. Descriptive only: no signal, no forecast, no
  bullish/bearish reading.

## Modules (`app/derivatives/`)

| File | Responsibility |
|---|---|
| `units.py` | `Quantity` with an explicit `Unit` (+ currency); explicit conversions; no implicit mixing |
| `models.py` | `Timing` (time model) and validated records: funding, open interest, long/short, liquidation, coverage |
| `funding.py` | Stage 7.1 funding collector (current + history) and `funding_view` (read side) |
| `funding_analytics.py` | Descriptive funding statistics (pure functions) |
| `open_interest.py` | Stage 7.2 open-interest collector (current + history) and `open_interest_view` (read side) |
| `open_interest_analytics.py` | Descriptive open-interest analytics per unit (pure functions) |
| `collecting.py` | Shared collector pieces: enable check, run limits (budget, circuit breaker), job timeout, instrument selection |
| `api.py`, `__main__.py` | Read-only `GET /derivatives/funding/...` and `GET /derivatives/open-interest/...`; CLI |
| `schemas.py` | Dataset registry: table, natural key, allowed filters, unit of every numeric column |
| `repository.py` | Idempotent batch upserts and point-in-time reads (`as_of` is mandatory); no network |
| `freshness.py` | `OK / STALE / PARTIAL / NO_DATA / UNSUPPORTED`, coverage of a time window, per-metric thresholds |

ORM tables live with the others in `app/database/models.py`; migration `0005` creates them (and
only them). Later collectors will use the existing exchange adapters (shared HTTP client, retries,
rate limiter, `CancelToken`) - there is no second HTTP client or limiter.

## Time model (no lookahead)

| Field | Meaning |
|---|---|
| `event_time` | when the value was measured / the event happened at the exchange |
| `period_start`, `period_end` | aggregation interval (NULL for point-in-time records) |
| `period_seconds` | 0 for point records, else the interval length |
| `slot_time` | dedupe key: `event_time` for point records, `period_start` for intervals |
| `available_at` | from when the value may be used in analysis |
| `received_at` | when this bot received it |
| `is_final` | False only for an interval that was still open when received |

Rules (enforced by `Timing`, all timestamps UTC, naive datetimes rejected):

* point records (snapshots, events): `available_at = event_time`;
* a **final** interval value is available no earlier than `period_end`. Reason, verified on OKX
  data: a 1H bucket labelled 10:00 holds the snapshot of about 10:55, and while the hour is still
  running it already contains the latest value - using it at 10:00 would be lookahead;
* `Timing.interval(..., finality_grace=...)` calls a bucket final only when it was received at
  least `AFA_DERIVATIVES_INTERVAL_FINALITY_GRACE_SECONDS` (default 300 s) after `period_end`; until
  then it stays provisional and can be replaced. The grace is a configurable safety margin, not a
  measured exchange delay (final rows are immutable, so finalising too early would be permanent);
* a **provisional** (still open) interval is available only from `received_at`, is replaced later
  by its final version and is excluded from reads unless explicitly requested;
* `event_time <= available_at <= received_at` (5 min clock-skew tolerance).

Reads (`DerivativesRepository.query/latest`) require `as_of` and return only rows with
`available_at <= as_of`; with `knowledge=RECEIVED` ("what the bot actually had") **both**
`received_at <= as_of` and `available_at <= as_of` must hold, so a clock-skewed value is never
returned early. Each dataset has required filters, because rows that differ in them are different
measurements: funding `kind`; open interest `source` + `period_seconds`; long/short `scope` +
`metric` + `period_seconds`. A read without them is rejected as ambiguous. Missing values stay
missing: no zero, no interpolation, no forward fill. `coverage()` returns intervals as known at
`as_of` (last_seen_at capped at as_of; an interval that ended later is returned as still open).

## Units

| Unit | Example | Stored as |
|---|---|---|
| contracts | 3,220,104.83 contracts | `oi_contracts`, `size_contracts` |
| coin | 32,201.05 BTC | `oi_coin` + `oi_coin_ccy`, `size_coin` + `size_coin_ccy` |
| USD notional | $1.91 bn (USD and USDT kept apart) | `oi_usd` + `oi_usd_ccy` |
| price | 59,387 USDT per BTC | `bankruptcy_price` + `price_ccy` |
| fraction | funding 0.0000481744 per interval | `rate`, `realized_rate` |
| percent | 0.0048 % | computed only by explicit conversion, never stored for rates |
| ratio | long/short accounts 2.71 | `ratio` |

* Adding, subtracting or comparing different units or currencies raises `UnitError`; quantities
  are never multiplied implicitly.
* Contracts become coins only through `ContractSize` = ctVal x ctMult in ctValCcy, taken from
  `ContractInfo` (OKX instruments). A missing contract size is an error - never assumed to be 1.
  Inverse contracts (ctValCcy = USD) convert to a USD notional, not to coins.
* `change()` returns the absolute change (same unit) and the percent change separately; the
  percent is `None` when the old value is 0.
* Funding rates apply per funding interval (OKX: 8 h, 4 h or 1 h, may change); `PeriodRate.rescaled`
  gives an explicitly labelled, non-compounded equivalent for comparisons.
* Exact operations (add, subtract, contract/notional conversions, fraction <-> percent) run in a
  local Decimal context with the Inexact trap: exact result or `UnitError`, never rounding by the
  global 28-digit context. Division-based values (percent change, `ratio_of`, `PeriodRate.rescaled`)
  can be non-terminating and are rounded to 50 significant digits (documented, not exact).
* Numbers are `Decimal` end to end. `ExactDecimal` columns are `NUMERIC(38, 18)` on PostgreSQL;
  SQLite (tests) stores canonical strings because it has no exact decimal type. `fit_decimal` checks
  precision and scale from the digit tuple (no Decimal context): a value that does not fit is
  rejected, never rounded.
* **SQLite caveat:** string storage means SQL `ORDER BY`, `<` and `>` on ExactDecimal columns compare
  text, not numbers, on SQLite. Only equality (unique keys) and the sign CHECK constraints are
  reliable there. The repository orders by `slot_time`, `id` only (tested); new code must never sort
  or range-filter numeric columns in SQL. PostgreSQL is the production database.

## Tables (migration 0005)

| Table | Natural key (idempotent upsert) | Notes |
|---|---|---|
| `derivative_funding_rates` | exchange, symbol, kind, funding_time, slot_time | kind `settled` (final, at funding_time) or `estimate` (observed before it) |
| `derivative_open_interest` | exchange, symbol, source, period_seconds, slot_time | snapshots (period 0) and exchange buckets kept apart by source/period |
| `derivative_long_short_ratios` | exchange, scope, symbol, metric, source, period_seconds, slot_time | metrics `accounts`, `top_trader_accounts`, `top_trader_positions` never mixed; scope instrument/currency |
| `derivative_liquidations` | exchange, symbol, slot_time, liquidated_side, size_contracts, bankruptcy_price | source not in the key: the same event via WebSocket and REST is stored once |
| `derivative_coverage_intervals` | exchange, dataset, scope, source, started_at | when a collector was really receiving; an open interval counts only up to `last_seen_at` |

Each table has an index on (exchange, symbol, available_at). Writes: one `save()` call is one
transaction (all rows or none; every ExactDecimal value is checked before any database work); the
write is an atomic `INSERT ... ON CONFLICT DO UPDATE ... WHERE stored.is_final IS FALSE AND
(incoming.is_final OR incoming.received_at > stored.received_at)`, so a final row is never
overwritten and a provisional row is always replaced by a newer or final version - even when another
writer inserted it a moment earlier. `SaveResult` is derived from the stored state afterwards:
inserted, updated, skipped_duplicates, skipped_stale (an older provisional, also one arriving after
the final; expected, logged at debug level) and conflicts (a different final value; not written,
logged as a warning). No candle data is duplicated.

## Freshness

`assess()` returns, per metric: `UNSUPPORTED` (not offered), `NO_DATA` (nothing known at as_of;
age is `None`, never 0), `STALE` (older than the metric's threshold), `PARTIAL` (coverage below the
minimum - unknown coverage counts as insufficient - or fewer items than expected) or `OK`. A value
not yet available at as_of raises `LookaheadError`. `coverage_fraction()` merges intervals and never
counts beyond `last_seen_at` or `as_of`.

## Configuration (`AFA_DERIVATIVES_*`, all optional, validated)

| Variable | Default | Meaning |
|---|---|---|
| `ENABLED` | false | master switch (Stage 7.0: no collector exists yet) |
| `EXCHANGE` | okx | only OKX offers the needed public endpoints |
| `MAX_SYMBOLS` | 50 | instruments tracked at most (1..500) |
| `LONG_SHORT_SYMBOLS` | empty | explicit list (exchange format); empty = most liquid up to the next limit |
| `LONG_SHORT_MAX_SYMBOLS` | 50 | <= MAX_SYMBOLS (1..300); ~3 requests per instrument and hour |
| `HISTORY_MAX_DAYS` | 90 | backfill depth limit (1..1500) |
| `BACKFILL_MAX_REQUESTS` | 300 | REST budget of one backfill run (0..20000) |
| `REQUEST_BUDGET_PER_CYCLE` | 120 | REST budget of one collection cycle (1..5000) |
| `BATCH_SIZE` | 500 | rows per database statement (1..5000) |
| `COOLDOWN_SECONDS` | 60 | between manual runs (0..86400) |
| `JOB_TIMEOUT_SECONDS` | 600 | one run (1..7200) |
| `MAX_CONSECUTIVE_FAILURES` | 3 | circuit breaker (1..100) |
| `FRESHNESS_FUNDING_SECONDS` / `_OPEN_INTEREST_` / `_LONG_SHORT_` / `_LIQUIDATIONS_` | 1800 / 900 / 7200 / 300 | per-metric max age |
| `LIQUIDATIONS_MIN_COVERAGE` | 0.9 | below this share of a window: PARTIAL |
| `SNAPSHOT_MIN_INTERVAL_SECONDS` | 300 | at most one stored snapshot per series and interval |
| `INTERVAL_FINALITY_GRACE_SECONDS` | 300 | an interval is final only when received this long after its end (1..86400) |
| `RETENTION_DAYS` | 0 | **reserved for a future stage, no effect**: no deletion exists, so only 0 (keep all history) is accepted |

## Limitations of the foundation

* Under concurrent writers the stored state is always correct (atomic conditional upsert), but
  when another writer inserted the same key between this call's check and its write, this call's
  version is reported as `inserted` although it technically replaced that concurrent row.
* An `as_of` query between a provisional and its final version does not see that slot (the
  provisional row was replaced): missing, not leaked.
* Values with more than 18 decimals or 20 integer digits are rejected (the whole save() call fails);
  collectors (7.1+) must decide explicitly how to handle such exchange values.
* Liquidations have no unique id at OKX; two genuinely distinct events with identical time, side,
  size and price would be stored once.
