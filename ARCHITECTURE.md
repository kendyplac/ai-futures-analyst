# Architecture

Principle: a **modular monolith**. One Python package (`app/`), one module per
responsibility, explicit one-way dependencies. Modules are split later into
services only if there is a measured need.

## Data flow

```
 market_data ──► database ◄── news ◄── (RSS / public sources)
     │              ▲  ▲        │
     │              │  │        ▼
     ├─► technical_analysis   ai_analyst (news classification)
     ├─► derivatives                │
     │              macro ──────────┤
     ▼                              ▼
          signals  (features → score → LONG / SHORT / NO TRADE)
              │
              ▼
            risk  (veto + levels + size proposal)
              │
      ┌───────┼───────────────┐
      ▼       ▼               ▼
  telegram  paper_trading   dashboard
                │
          backtesting (replays the same pipeline over stored history)
```

1. `market_data` ingests and normalizes candles, trades and tickers → `database`.
2. `technical_analysis` and `derivatives` turn stored data into features.
3. `news` and `macro` produce event-risk and sentiment context; `ai_analyst`
   classifies news and writes structured commentary (never raw trade orders).
4. `signals` combines all features into a scored decision.
5. `risk` can veto or adjust any signal and proposes stop/target/size.
6. Output goes to `telegram`, `paper_trading` and `dashboard`.
7. `backtesting` replays the same signal + risk code on historical data.
8. `monitoring` observes every step (health, errors, data freshness).

## Dependency rules

Arrows point to what a module may import. No cycles. `core` and `config` are
imported by everyone and import nothing from the app.

| Module | Responsibility | May depend on |
|---|---|---|
| `config` | Typed settings from env vars; secrets as `SecretStr` | – |
| `core` | Logging, shared domain types, errors, utilities | `config` |
| `database` | SQLAlchemy models, sessions, migrations, repositories | `core`, `config` |
| `market_data` | Exchange REST/WebSocket clients, normalization, gap handling | `core`, `database` |
| `technical_analysis` | Indicators, multi-timeframe features, market structure | `core`, `market_data` types |
| `derivatives` | Open interest, funding, liquidations, long/short ratio | `core`, `market_data`, `database` |
| `news` | Collect news from approved official sources, dedupe, store revisions, rule-based analysis (Stage 8) | `core`, `config`, `database`, `market_data` (HTTP building blocks, OKX adapter) |
| `macro` | Collect the official macro calendar, store revisions, rule-based taxonomy, event-risk windows and scores (Stage 9) | `core`, `config`, `database`, `news` (feed fetcher), `derivatives` (run limits, API helpers), `market_data` (HTTP building blocks, single-instance lock) |
| `ai_analyst` | LLM news classification and market commentary, with schema-validated outputs, cost limits and no trading authority (Stage 10) | `core`, `config`, `database`, `news`, `macro`, `derivatives` (overview, API helpers), `market_data` (candle repository, single-instance lock) |
| `signals` | Feature aggregation, explainable scoring, LONG / SHORT / NO TRADE decision with stored inputs (Stage 11); experimental 5m / 15m rules with multi-timeframe context (Stage 12) | `core`, `config`, `database`, `technical_analysis`, `derivatives`, `news`, `macro`, `ai_analyst` (stored outputs), `market_data` (candle repository) |
| `risk` | Deterministic risk assessment of stored signals: stop, targets, reward/risk after fees, vetoes, position size from explicit account inputs within caps (Stage 12.5) | `core`, `config`, `database`, `signals` (repository, verification, input readers, timeframe names), `technical_analysis`, `market_data` (candle repository), `derivatives` (API helpers) |
| `backtesting` | Point-in-time replay of the production signal and risk engines, trade simulation with assumed costs, portfolio accounting, metrics with uncertainty, chronological splits, rule analysis, stored verifiable runs (Stage 13) | `config`, `database`, `signals` (readers, rules), `risk` (readers, engine, sizing), `market_data` (candle repository), `derivatives` (funding history, API helpers) |
| `research` | Coverage and quality of stored history, 4H open-interest derivation check, planned resumable collection on the existing collectors, factor analysis and pre-registered filter experiments on stored backtest runs (Stage 13.5) | `config`, `database`, `market_data`, `derivatives` (collectors, repository), `backtesting` (stored runs), `signals` (symbol validation) |
| `paper_trading` (Stage 14) | Versioned, immutable strategy configurations; forward runs that evaluate a frozen version on new data; append-only decisions; SIMULATED positions and account; the tick (collection + runs); read-only `/paper/*` API and CLI | `backtesting` (replay `evaluate`, simulator), `risk` (`size_position`), `signals` (rules registry), `research` (collection runs), `database` |
| `telegram` | Notifications and commands | `signals`, `paper_trading`, `monitoring` |
| `dashboard` | Read-only web UI/API over stored data | `database`, `monitoring` |
| `monitoring` | Health checks, data-freshness, error alerts | `core`, `database` |

`app/main.py` is the composition root (FastAPI app, wiring).

## Cross-cutting rules

- **No fabricated data.** Missing data is represented as missing, never filled in.
- **No execution.** Order execution does not exist and would require a separate,
  explicitly approved stage after extensive testing.
- **Secrets** only via environment variables, typed `SecretStr`, never logged.
- **Graceful degradation:** if a data source is unavailable (e.g. region-blocked),
  the system reports it and outputs NO TRADE rather than guessing.
- **Testability:** pure logic (indicators, scoring, risk) has no I/O and is unit-tested.
- **Storage:** PostgreSQL via SQLAlchemy 2.x; schema changes only through Alembic migrations (`alembic/versions`). The app never creates tables itself. Redis only if a measured need appears.
- **Database URL** is a secret (`AFA_DATABASE_URL`); health checks log only exception types, never connection strings.

## Market data module (Stage 3)

```
ExchangeAdapter (ABC)  <-- BinanceUsdmAdapter (httpx, retries, rate limiter, validation)
        |
MarketDataService ---> universe.select_universe (real listing -> selected / unavailable)
        |          \--> gaps.find_missing_ranges
        v
CandleRepository ---> market_candles (PostgreSQL NUMERIC, UTC, unique per candle)
        ^
api.py: /market/candles reads the DB only; /market/status and /market/symbols query the adapter
```

- New exchanges: implement `ExchangeAdapter`, register it in `create_adapter`. The
  configured exchange is the only one used; there is no automatic fallback.
- Candles carry `exchange`, `source` and `is_final`. Test data is labelled
  `synthetic_test_fixture` and never mixes with real sources.
- Data flow: exchange -> adapter (validate, UTC, Decimal) -> service (diff against DB,
  paginate) -> repository (idempotent upsert) -> database -> API / later stages.

## Multiple exchanges (Stage 3.1)

```
ExchangeAdapter (ABC)
   `-- HttpExchangeAdapter   shared: retries, exponential backoff, rate limiter, HTTP -> FailureCategory
         |-- BinanceUsdmAdapter   (pagination: forward)
         `-- OkxSwapAdapter       (pagination: backward; envelope errors via _check_payload)
```

- Shared and reused by every exchange: domain models, `validate_candle`, `WeightRateLimiter`,
  `ExchangeError`/`FailureCategory`, `select_universe`, `CandleRepository`, `MarketDataService`,
  the API and the `market_candles` table.
- Exchange-specific code is limited to endpoints, payload parsing and mapping instruments into
  the normalized `ContractInfo` (including `asset_class`, so non-crypto contracts are excluded).
- `fetch_candles` has a documented contract: `pagination="forward"` returns the oldest `limit`
  candles of a range, `"backward"` the newest; the service pages accordingly.
- Optional ticker / funding / open-interest / mark-price calls exist on the interface and
  raise `unsupported` where an adapter has not implemented them (Binance, for now).
- Exchanges never substitute for each other; every request names its exchange explicitly.

## Real-time stream (Stage 4)

```
OKX public WS  --tickers-->  ConnectionManager("public")  \
OKX business WS --candles--> ConnectionManager("business") --> StreamService._on_message
                                   | reconnect, heartbeat,           |  parse_message (validation)
                                   | backoff, resubscribe            v
                                                             StreamProcessor
                                      ticker: latest per symbol (ordered by exchange ts)
                                      candle: open -> memory only; confirmed -> CandleRepository
                                      gap / lost confirm / DB failure -> on_gap(series)
                                                                      |
              OkxSwapAdapter (REST)  <-- recovery worker <-- pending series (coalesced)
              MarketDataService.recover_recent  -> validated, idempotent save

StreamState --every N s--> stream_snapshots (1 row) --> /market/stream/*, CLI status/latest
```

* Modules: `stream/messages.py` (parsing), `connection.py` (one resilient socket),
  `processor.py` (integrity rules), `service.py` (orchestration, leadership, recovery),
  `state.py` (state + health rules), `snapshots.py`/`view.py`/`api.py` (read side),
  `lock.py` (single instance), `__main__.py` (CLI).
* Reused, not duplicated: `build_candle`/`validate_candle` (REST and WS parse candles with the
  same code), `CandleRepository` (idempotent, final candles immutable), `OkxSwapAdapter` and
  `MarketDataService` for recovery, `select_universe`, `Backoff`-style retry settings.
* The stream is a single writer; the API only reads the snapshot, so any number of API workers
  can serve status without opening exchange connections.

## Analytical engine (Stage 5)

`app/technical_analysis/` (the module reserved for it since Stage 1) is a read-only consumer of
`market_candles`:

* `indicators.py` - pure functions on float lists (no I/O, no state); `None` = not defined.
* `series.py` - converts stored candles into a clean series and records data-quality problems
  (duplicates, invalid rows, gaps, zero volume, provisional candles) as warnings.
* `structure.py` - swing points, swing structure, zones, consolidation, range events.
* `engine.py` - `AnalysisEngine` (reads through `CandleRepository`) and `analyze_series`.
* `mtf.py` - multi-timeframe comparison. `api.py` - `GET /analysis/{exchange}/{symbol}`.

Dependencies point one way: `technical_analysis` -> `market_data` (repository, timeframes,
gap detection) -> `database`. Nothing in earlier stages imports it. No new third-party packages.
Outputs are descriptive states; the future `signals` module (Stage 11) is where any decision
logic would live, after backtesting.

## Market scanner (Stage 6)

`app/scanner/` sits on top of the read-only layers: `universe.py` (exchange instrument list +
batched tickers -> eligible universe, cached), `service.py` (bounded worker pool, REST-fill budget,
single-scan lock, cancellation, persistence in `scanner_runs`), `conditions.py` and `ranking.py`
(pure functions over Stage 5 results), `api.py` (`/scanner/*`), `__main__.py` (CLI).
Dependencies: scanner -> technical_analysis -> market_data -> database. It reuses the exchange
adapters (shared, now thread-safe rate limiter), `MarketDataService.recover_recent` for fills,
`build_series`/`analyze_series`/`compare_timeframes` for analysis and `SingleInstanceLock` for
"one scan per exchange". No WebSocket subscriptions, no orders, no signals.

Concurrency model (after the Stage 6 audit): one `ThreadPoolExecutor(max_workers=max_concurrency)`
per scan (hard thread limit), cooperative cancellation through `market_data/cancellation.py`
(a thread-local `CancelToken` checked by the scanner between stages and by `HttpExchangeAdapter`
before each attempt, after each response and during back-off; a no-op for code that installs no
token), scan guards released only after the executor has shut down, a periodic advisory-lock
check, and a per-scan fill circuit breaker. Results are split into the main ranking (converged
indicators on every timeframe) and a separate PRELIMINARY ranking.

## Derivatives foundation (Stage 7.0)

`app/derivatives/` (the module reserved for it since Stage 1) holds the shared base for funding,
open interest, long/short ratios and liquidations: `units.py` (explicit units, no implicit mixing),
`models.py` (time model `Timing` - event_time / period / available_at / received_at / is_final - and
validated records), `schemas.py` (dataset registry), `repository.py` (idempotent upserts,
point-in-time reads with a mandatory `as_of`, no network) and `freshness.py` (OK / STALE / PARTIAL /
NO_DATA / UNSUPPORTED, coverage). Tables are in `app/database/models.py`, created by migration 0005;
`ExactDecimal` keeps decimals exact on PostgreSQL and SQLite. `ContractInfo` gained optional
contract-spec fields (ctVal, ctValCcy, ctMult, settle currency, linear/inverse) parsed by the OKX
adapter. Dependencies: derivatives -> market_data (models), database, config. No collector, no
scheduler and no scanner integration exist yet. Details: [docs/DERIVATIVES.md](docs/DERIVATIVES.md).

Stage 7.1 adds `funding.py` (collector + read side), `funding_analytics.py`, a read-only
`/derivatives/funding/...` route and a CLI. The OKX adapter gained `fetch_funding_rates_all`
(`instId=ANY`, per-row validation) and `fetch_funding_rate_history` (one page); paging, budgets,
the circuit breaker and the job timeout live in the collector. No new tables.

Stage 7.2 adds `open_interest.py` (collector and read side), `open_interest_analytics.py`, a
read-only `/derivatives/open-interest/...` route and `oi-*` CLI commands. The OKX adapter gained
`fetch_open_interest_all` (all SWAPs, validated per row) and `fetch_open_interest_history` (one page
of one bar size). The enable check, run limits, job timeout and instrument selection shared by both
collectors moved unchanged from `funding.py` to `collecting.py`. No new tables or migrations, and no
scanner integration.

Stage 7.3 adds `long_short.py` (collector and read side for four separate OKX statistics),
`long_short_analytics.py`, a read-only `/derivatives/long-short/...` route and `ls-*` CLI commands.
The OKX adapter gained `fetch_long_short_history` (one page of one dataset, with weighted rate
limiting). `step_statistics`, `change` and `missing_bars` in `open_interest_analytics.py` are now
shared with long/short. The long/short repository reads now require `source`. No new tables or
migrations, and no scanner integration.

Stage 7.4 adds `liquidations.py`, an asyncio collector for OKX's public `liquidation-orders`
WebSocket. It reuses the Stage 4 `ConnectionManager`, `Backoff` and `SingleInstanceLock`, does its
database work in worker threads and records coverage intervals. Alongside it come
`app/market_data/okx_liquidations.py` (frame parsing), `liquidations_analytics.py`, a read-only
`/derivatives/liquidations/...` route and `liquidations-*` CLI commands. The collector is started
only by `liquidations-start` and is not embedded in the API process.

The repository's conflict check is now dataset-specific (`Dataset.ignored_for_conflict`): for
liquidations, a later re-delivery is a duplicate. No new tables or migrations, and no scanner
integration.

Stage 7.5 adds read-only horizon analytics over 1h / 4h / 24h in pure modules that never read
storage, the network or the clock: `alignment.py` (the overview contract, the OKX period -> candle
timeframe mapping and point-in-time bucket/candle alignment), `horizon_change.py` (statuses, the
exact-end bar series and change arithmetic, shared by the bar analytics), `oi_price.py` (open
interest and price vs open interest), `long_short_changes.py`, `funding_changes.py` and
`liquidation_windows.py`. `horizon_views.py` is their only database side: it reads one series as
known at `as_of` (`Knowledge.AVAILABLE`, candles by market time and only once ended), derives the
thresholds from the settings, passes the rows unchanged to the analytics and builds the response
envelope and the overview, which isolates a failing component. `api.py` exposes six additive GET
routes and `__main__.py` the `overview` command, which prints the route's JSON. Dependencies:
derivatives -> market_data (candle repository, OKX periods). No new tables, migrations, collectors
or settings; computed on request, nothing cached. Details: [docs/DERIVATIVES.md](docs/DERIVATIVES.md).

## News intelligence (Stage 8)

`app/news/` collects six approved official, keyless sources (OKX announcements and system status, Federal
Reserve and CFTC press-release RSS) and analyses them with deterministic rules - no LLM, no AI classification,
no signals. `sources.py` is the source registry (credibility, identity rule, poll floor, terms). `fetch.py`
does conditional GET with size, content-type, redirect, rate and retry limits, reusing the market-data
`WeightRateLimiter`, `FailureCategory` / `ExchangeError` and cooperative cancellation; the OKX endpoints are two
additive `OkxSwapAdapter` methods. `parse.py` reads RSS 2.0 / Atom with `defusedxml` (DTDs and entities
forbidden) and the OKX JSON; `normalize.py` cleans text, URLs and timestamps and forms stable ids.
`repository.py` stores items, revisions (nothing is overwritten), stories, analyses, symbols and per-source
state (migration 0006, additive) and reads them point-in-time by this bot's knowledge time (first seen, revision
seen, analysis computed). `entities.py` and `analysis.py` are pure: symbols with ambiguous-ticker protection,
categories, 0-100 scores and a direction that is `unknown` unless an explicit event rule applies, each with its
evidence, under a rules version. `collector.py` runs one collection (disabled unless `AFA_NEWS_ENABLED=true`,
per-source failure isolation and back-off, run budget and job timeout); `views.py`, `api.py` (read-only
`/news/*`) and `__main__.py` (CLI, with an optional foreground loop under the existing `SingleInstanceLock`) are
the read side. News is independent of the derivatives analytics: the Stage 7.5 overview contract is unchanged,
and both can be read for the same `as_of`. Nothing is scheduled. Details: [docs/NEWS.md](docs/NEWS.md).

## Macro calendar & event risk (Stage 9)

`app/macro/` collects two verified official sources - the Federal Reserve Board's calendar JSON and the FOMC
target range changes page - and derives event risk with deterministic rules: no AI, no signals, no price
direction. `sources.py` is the registry (URL, poll floor, time zone, accepted content types, terms). Fetching
reuses the Stage 8 `FeedFetcher` (conditional GET, size, redirect, rate and retry limits; an additive per-call
`content_types` parameter) and the derivatives `RunLimits` / job timeout. `parse.py` reads the calendar (BOM,
day lists) and the rate tables (locale-independent dates); `normalize.py` forms canonical names, stable event
keys and exact US Eastern -> UTC times (`zoneinfo`, `tzdata`). `repository.py` stores events, revisions with
merge semantics (calendar fields vs attached values, nothing overwritten), analyses and per-source state
(migration 0007, additive), unlists future events a complete response no longer lists, attaches each target
range change to its decision day, and reads point-in-time by knowledge time. `analysis.py` (taxonomy) and
`risk.py` (windows, status, scores, aggregation; direction always `unknown`) are pure. `collector.py` runs one
collection (disabled unless `AFA_MACRO_ENABLED=true`); `views.py`, `api.py` (read-only `/macro/*`, with the
versioned `/macro/risk` contract for Stages 10-11) and `__main__.py` (CLI with identical JSON and an optional
foreground loop under the existing `SingleInstanceLock`) are the read side. The Stage 7.5 overview contract and
the derivatives analytics are unchanged. Nothing is scheduled. Details: [docs/MACRO.md](docs/MACRO.md).

## AI analyst (Stage 10)

`app/ai_analyst/` asks a language model (Claude, through the official `anthropic` SDK - the stage's only new
dependency) to classify news and to write descriptive commentary; it has no trading authority and nothing imports it
from a decision path. `llm.py` sends one Messages API request (structured outputs with the JSON schema of a Pydantic
model, `effort`, a cached system block, the server-side refusal fallback) and turns every outcome into a result with
a status, usage and request id. `schemas.py` defines outputs without any order, direction or probability field;
`prompts.py` holds the versioned prompts (data as delimited, untrusted JSON). `guard.py` rejects trade instructions,
price predictions and probability claims; `validate.py` checks quoted evidence and input paths against the inputs.
`pricing.py` and `budget.py` estimate costs and admit a request only within the per-run, size, rolling daily-token and
daily-cost limits on its worst case. `repository.py` stores requests (`ai_runs`), classifications and commentaries
(migration 0008, additive) and reads them point-in-time by creation time. `service.py` runs the two jobs: news
classification of Stage 8 revisions, and commentary from the Stage 7.5 overview, the Stage 8 news summary and the
Stage 9 macro risk computed at one `as_of` (each isolated; old `as_of` refused because of the model's own knowledge).
`views.py`, `api.py` (read-only `/ai/*`, never calls the model) and `__main__.py` (CLI; generation under a
single-instance lock, `--dry-run` sends nothing) are the read side. The Stage 7.5 overview contract, news and macro
are unchanged. Nothing is scheduled. Details: [docs/AI_ANALYST.md](docs/AI_ANALYST.md).

## Signals & scoring (Stages 11-12)

`app/signals/` turns the point-in-time results of every analysis stage into an explainable LONG / SHORT / NO TRADE;
it has no trading capability and nothing executes its output. `inputs.py` builds one snapshot at a single `as_of`
through each stage's own interface: Stage 5 `build_series` / `analyze_series` on candles closed by `as_of` (the
Stage 5 engine has no `as_of`, so its building blocks are used and Stage 5 is unchanged), the Stage 7.5
`overview_view`, the Stage 8 `items_view` with a first-seen coverage check, the Stage 9 `risk_view` and stored,
validated Stage 10 outputs; each component is isolated. `scoring.py` is pure and versioned (`signal-rules-1`):
directional components (technical, derivatives price/OI, news) normalised over the available ones, cautions and
blocks, and the explanation; the AI is caution-only. `repository.py` stores signals append-only (migration 0009)
with inputs, parameters, rules version and input hash, read point-in-time by creation time. `service.py` generates
(a deliberate CLI operation; database reads only) and verifies (re-computation from the stored snapshot).
`views.py`, `api.py` (read-only `/signals/*`) and `__main__.py` (CLI with identical JSON) are the read side. Stages
5 - 10 and the Stage 7.5 overview contract are unchanged. Nothing is scheduled. Details: [docs/SIGNALS.md](docs/SIGNALS.md).

Stage 12 adds the short timeframes 5m and 15m without touching the 1H / 4H path. `rules.py` is the rules registry: it
maps a timeframe to its rules version (1H / 4H `signal-rules-1`, 5m / 15m `signal-rules-intraday-1`). It normalises
timeframe names (`1h` -> `1H`; `1M` is OKX's month and is rejected) and re-computes a stored signal with exactly the
version and parameter set it was made with. `inputs.technical_intraday` analyses the signal timeframe and its context
timeframes (5m: 15m, 1h, 4h; 15m: 1h, 4h) with the same Stage 5 building blocks, each from candles closed by `as_of`.
It also records data gaps, ATR %, volume state and volume-confirmed breakouts. The derivatives snapshot at 5m / 15m
records the open-interest change at that resolution; the Stage 7.5 price vs OI pairing stays UNSUPPORTED there, so
Stage 7.5 is unchanged. `scoring_intraday.py` is the pure short-timeframe scorer: technical, alignment and
derivatives components; countertrend handling; noise, volume, breakout and crowding cautions; a cost floor on ATR
against an assumed fee; and a `timeframe_alignment` report. It reuses the Stage 11 helpers without changing them.
Short-timeframe signals are experimental until Stage 13 backtesting. No migration was needed: `signals.timeframe`
already holds `15m`.

## Risk management (Stage 12.5)

`app/risk/` evaluates a STORED LONG / SHORT signal and never creates a direction or trades. Its modules:

* `inputs.py` builds one point-in-time snapshot at the assessment `as_of`, which must be at or after the signal's
  creation:
  * the signal's reference fields, and whether it still verifies;
  * the Stage 5 analysis of the signal's timeframe on candles closed by `as_of`: the exact stored close as entry
    reference, ATR, volatility state, freshness, consecutive candles and confirmed swings;
  * funding and macro event risk through the Stage 11 readers;
  * exactly the account and instrument inputs the user supplied, validated, never defaulted.
* `engine.py` is pure and versioned (`risk-rules-1`):
  * the ATR / structure stop and targets, with reward/risk after an assumed fee;
  * cautions that reduce the suitability, and vetoes with reason codes (fail closed);
  * Decimal position sizing within exposure, leverage and aggregate-risk caps;
  * timeframe-specific parameters.
* `repository.py` stores assessments append-only in `risk_assessments` (migration 0010). A foreign key points to
  `signals`, which is never modified. Each row holds the snapshot, its hash, the parameters, the result and queryable
  columns.
* `service.py` assesses (a deliberate CLI operation; database reads only) and verifies (re-computation plus a column
  check).
* `views.py`, `api.py` (read-only `/risk/*`, no trading endpoint) and `__main__.py` (CLI with identical JSON) are the
  read side.

Stages 11 / 12 and the signal endpoints are unchanged. Details: [docs/RISK.md](docs/RISK.md).

## Backtesting (Stage 13)

`app/backtesting/` measures the existing rules on stored history; it never trades and never writes the production
`signals` / `risk_assessments` tables. Its modules:

* `replay.py` calls the production readers (`signals.inputs.gather`, `risk.inputs.gather`) and engines
  (`signals.rules.score_for`, `risk.engine.assess`) at each bar close `t`. Point in time is guaranteed by the readers
  themselves. Two documented modes change parameters only: `macro_mode` and `ai_mode`.
* Only after all decisions exist does `service.load_market` read the period's candles and settled funding, for
  outcomes.
* `simulator.py` is pure Decimal trade simulation: next-open entries, gaps, stop-first on ambiguous bars unless 5m
  bars resolve it, partial exits, time / end exits, assumed costs and funding.
* `portfolio.py` runs one hypothetical account per segment and cost scenario: Stage 12.5 `size_position` with the
  realized equity and the open risk, one position per symbol, concurrency, exposure and margin limits.
* `metrics.py` and `analysis.py` compute the results: Wilson / bootstrap intervals, breakdowns, and a counterfactual
  rule analysis in R.
* `repository.py` stores runs append-only (migration 0011: `backtest_runs`, `backtest_decisions`,
  `backtest_trades`), completed in one transaction and never updated.
* `service.verify` re-hashes and re-computes; `verify_replay` re-runs.
* `views.py`, `api.py` (read-only `/backtests/*`) and `__main__.py` (CLI with identical JSON; long runs report
  progress and stop safely) are the read side.

Details: [docs/BACKTESTING.md](docs/BACKTESTING.md).

## Data collection & strategy research (Stage 13.5)

`app/research/` adds no new data source and no second implementation of anything. Its modules:

* `coverage.py` reads what is stored and reports spans, missing bars, gaps, outliers, provisional rows, sources and
  publication lags per symbol, timeframe and source.
* `oi_aggregation.py` derives 4H open interest from 1H observations (stock semantics, last observation at the exact
  boundary, point in time) and compares it with the native series. It is a cross-check; the signals read the native
  4H series.
* `collect.py` plans and tracks collections over the existing collectors:
  * a plan with caps, a dry run from stored data, per-item progress in `collection_runs` (migration 0012);
  * resume of unfinished items, and a gap report after each item.
* `experiments.py` turns a stored backtest run (backtest engine 2 records) into non-overlapping research trades in R.
  It runs factor analysis and the pre-registered one-variable filters of `research-filters-1` under a fixed
  protocol: training, then validation, then forward-only out-of-sample for a frozen candidate. The run's own later
  segment is never used.
* Verdicts are stored append-only in `research_experiments`.
* `views.py`, `api.py` (read-only `/research/*`) and `__main__.py` (CLI with identical JSON) are the read side.

Details and results: [docs/STRATEGY_RESEARCH.md](docs/STRATEGY_RESEARCH.md).

Stage 13.6 adds `variants.py`: pre-registered candidate variants (filter, scaled levels or delayed entry) that are
re-simulated on a stored run's bars with the Stage 13 simulator.

## Forward testing / paper trading (Stage 14)

`app/paper_trading/` is SIMULATED; there is no order path anywhere.

* **`strategies.py`.** Materializes a version's complete configuration once (`freeze`). It is hashed and stored
  immutable in `strategy_versions`, with a status (baseline / experimental / frozen_forward / validated, the last
  never set by code).
* **`engine.py`.** `tick` takes a lock in `paper_ticks`, collects through the Stage 13.5 collection runs, then
  advances every active `forward_runs` row. For each run it:
  * verifies the configuration hash and rule versions (a mismatch invalidates the run);
  * evaluates every due bar close with `app.backtesting.replay.evaluate`, using the run's stored parameters and
    `as_of` = the bar close;
  * applies overlays and portfolio checks (`size_position`), storing decisions append-only in `forward_decisions`;
  * re-simulates positions on stored final bars with `simulate_trade`, appending fills to
    `paper_position_events` (a disagreement is a `conflict`, never a rewrite);
  * stores an account snapshot in `paper_equity`.
* **`views.py`.** Metrics (reusing `backtesting.metrics.trade_metrics`), breakdowns, NO TRADE categories, equity,
  health and the evaluation verdict against fixed thresholds. `api.py` (GET only) and `__main__.py` return the same
  JSON.

Migration 0013 adds the seven tables. Details: [docs/FORWARD_TESTING.md](docs/FORWARD_TESTING.md).

### Stage 14.1 additions

* **`app/research/instruments.py`.** The fixed 15-coin target universe and its stages (5 / 10 / 15); a live,
  public-data instrument check (specifications and order-book snapshots through two new read-only OKX adapter
  methods, `fetch_instrument_specs` and `fetch_order_book`), stored append-only in `instrument_checks` (migration
  0014); and `readiness`, a read-only per-coin admission under rules fixed in advance. Read side: `GET
  /research/instruments`, `GET /research/readiness` and the matching CLI commands.
* **`app/paper_trading`.** Staged versions `forward-u5-1` / `-u10-1` / `-u15-1` (same rules, admission gate at
  `start`); `tick_plan` (outage backfill up to 7 days, any number of symbols); an atomic tick start; optional macro /
  news refresh with the existing collectors; live vs catch-up evaluation; health per active-run symbol with macro /
  news context; `backup.py` (verified SQLite online copy).

Details: [docs/UNIVERSE.md](docs/UNIVERSE.md).
