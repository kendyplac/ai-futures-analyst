# Derivatives data (Stage 7)

Public, read-only derivatives market data: funding rates, open interest, long/short ratios and
liquidations. No API keys, no orders, no signals.

**Stage 7.0 (this foundation)** adds the time model, units, tables, repository, freshness and
settings. It contains **no collectors**: nothing calls an exchange and nothing is scheduled
(`AFA_DERIVATIVES_ENABLED=false`). Collectors follow in 7.1 (funding), 7.2 (open interest),
7.3 (long/short), 7.4 (liquidations).

## Modules (`app/derivatives/`)

| File | Responsibility |
|---|---|
| `units.py` | `Quantity` with an explicit `Unit` (+ currency); explicit conversions; no implicit mixing |
| `models.py` | `Timing` (time model) and validated records: funding, open interest, long/short, liquidation, coverage |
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
* a **provisional** (still open) interval is available only from `received_at`, is replaced later
  by its final version and is excluded from reads unless explicitly requested;
* `event_time <= available_at <= received_at` (5 min clock-skew tolerance).

Reads (`DerivativesRepository.query/latest`) require `as_of` and return only rows with
`available_at <= as_of` - or, with `knowledge=RECEIVED`, `received_at <= as_of` ("what the bot
actually had"). Missing values stay missing: no zero, no interpolation, no forward fill.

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
* Numbers are `Decimal` end to end. `ExactDecimal` columns are `NUMERIC(38, 18)` on PostgreSQL;
  SQLite (tests) stores canonical strings because it has no exact decimal type. A value that does
  not fit is rejected, never rounded silently.

## Tables (migration 0005)

| Table | Natural key (idempotent upsert) | Notes |
|---|---|---|
| `derivative_funding_rates` | exchange, symbol, kind, funding_time, slot_time | kind `settled` (final, at funding_time) or `estimate` (observed before it) |
| `derivative_open_interest` | exchange, symbol, source, period_seconds, slot_time | snapshots (period 0) and exchange buckets kept apart by source/period |
| `derivative_long_short_ratios` | exchange, scope, symbol, metric, source, period_seconds, slot_time | metrics `accounts`, `top_trader_accounts`, `top_trader_positions` never mixed; scope instrument/currency |
| `derivative_liquidations` | exchange, symbol, slot_time, liquidated_side, size_contracts, bankruptcy_price | source not in the key: the same event via WebSocket and REST is stored once |
| `derivative_coverage_intervals` | exchange, dataset, scope, source, started_at | when a collector was really receiving; an open interval counts only up to `last_seen_at` |

Each table has an index on (exchange, symbol, available_at). Final rows are immutable; a different
value for a final key is counted as a conflict and not written. Provisional rows are replaced by
newer or final versions. No candle data is duplicated.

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
| `RETENTION_DAYS` | 0 | 0 = keep all history (no deletion exists) |

## Limitations of the foundation

* The repository checks existing keys before inserting; under concurrent writers the unique
  constraint plus `ON CONFLICT DO NOTHING` prevent duplicates, but a lost race is counted as a
  skip rather than re-evaluated.
* An `as_of` query between a provisional and its final version does not see that slot (the
  provisional row was replaced): missing, not leaked.
* Values with more than 18 decimals or 20 integer digits are rejected; collectors (7.1+) must
  decide explicitly how to handle such exchange values.
* Liquidations have no unique id at OKX; two genuinely distinct events with identical time, side,
  size and price would be stored once.
