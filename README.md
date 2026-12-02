# AI Futures Analyst Bot

Cryptocurrency futures **market analysis and signal system**. It will monitor
liquid USDT perpetual futures 24/7, combine technical, derivatives, news and
macro data, and eventually send LONG / SHORT / NO TRADE signals to Telegram.

> **Safety:** this project is analysis-only. There is no real-money trading and
> no order execution. Nothing here is financial advice, and no strategy is
> claimed to be profitable until it is verified by honest backtesting and paper
> trading.

## Status

- **Stage 1 — Foundation** (done): skeleton, configuration, logging, `GET /health`, tests.
- **Stage 2 — Database & Docker** (done): PostgreSQL + SQLAlchemy + Alembic migrations,
  Dockerfile, docker-compose, DB status in `/health`.

- **Stage 3 — Market data** (code complete; **not verified against live Binance data**, see
  limitations below): Binance USDⓈ-M public adapter, symbol universe, historical candle
  download into PostgreSQL, read-only `/market/*` endpoints, GitHub Actions CI.

- **Stage 3.1 — OKX as a second data source** (done, **verified against the real OKX public API**
  from the build environment): OKX USDT perpetual swaps, candles + ticker + funding rate +
  open interest + mark/index price.

- **Stage 4 — Real-time stream** (done): OKX public WebSocket (tickers + candles) with
  reconnect, heartbeat, REST gap recovery, status API. Verified against the live OKX
  WebSocket from the build environment (details in the report and the section below).

- **Stage 5 — Analytical core** (done): read-only indicators (EMA 20/50/200, RSI, MACD, ATR, ADX,
  Bollinger, volume SMA, relative volume, VWAP, OBV), market structure, multi-timeframe
  comparison and `GET /analysis/{exchange}/{symbol}`. Descriptive only - see
  [docs/ANALYSIS.md](docs/ANALYSIS.md).

- **Stage 6 — Market scanner** (done): read-only discovery of OKX USDT perpetuals, descriptive
  conditions, transparent attention ranking, `/scanner/*` API and CLI - see
  [docs/SCANNER.md](docs/SCANNER.md). Scores are not trading signals or profit probabilities.

- **Stage 7 — Derivatives metrics** (done): public OKX funding rates, open interest, long/short
  ratios and the liquidation stream (manual collectors, off by default), descriptive analytics, and
  (7.5) 1h / 4h / 24h horizon changes, price vs open interest and an overview of one instrument at
  one `as_of` - see [docs/DERIVATIVES.md](docs/DERIVATIVES.md). Not signals.

- **Stage 8 — News intelligence** (done): official keyless sources (OKX announcements and system
  status, Federal Reserve and CFTC press releases), history with revisions, deterministic rule-based
  categories, symbols, scores and direction (`unknown` by default) - see [docs/NEWS.md](docs/NEWS.md).
  No AI, not signals.

- **Stage 9 — Macro calendar & event risk** (done): the Federal Reserve Board's own calendar and FOMC
  target range changes (verified official sources), history with revisions, a rule-based taxonomy and
  explainable event-risk windows and scores; direction is always `unknown` - see
  [docs/MACRO.md](docs/MACRO.md). No AI, not signals, no price prediction.

- **Stage 10 — AI analyst** (done): Claude (official Anthropic SDK) classifies news and writes descriptive
  instrument commentary from the point-in-time Stage 7.5 / 8 / 9 inputs; schema-validated output, a content guard
  (no trade instructions, predictions or probabilities), evidence checks, hard cost limits, off by default - see
  [docs/AI_ANALYST.md](docs/AI_ANALYST.md). No trading authority, not signals.

- **Stage 11 — Signals & scoring** (done): one explainable, versioned scoring engine reads the point-in-time
  results of Stages 5, 7.5, 8, 9 and 10 at one `as_of` and outputs LONG / SHORT / NO TRADE with every factor, caution
  and NO TRADE reason; each signal stores its inputs, parameters and rules version and can be re-computed and verified
  - see [docs/SIGNALS.md](docs/SIGNALS.md). The score is not a probability; nothing is traded.

- **Stage 12 — Short-timeframe signals (5m / 15m)** (done, **experimental**): separate, versioned rules
  (`signal-rules-intraday-1`) with multi-timeframe context (5m entry timing, 15m confirmation, 1h / 4h trend),
  countertrend cautions and blocks, noise / volume / false-breakout cautions and a cost floor on ATR against an
  assumed fee. Spread and slippage are not measured; the signals are not validated against execution costs. The 1H / 4H
  signals are unchanged - see [docs/SIGNALS.md](docs/SIGNALS.md#short-timeframes-5m--15m-stage-12-experimental).
  Experimental until validated by Stage 13 backtesting.

- **Stage 12.5 — Risk management** (done): a deterministic, versioned risk assessment (`risk-rules-1`) of stored
  LONG / SHORT signals. It proposes:
  * an ATR / structure stop on the right side of the entry;
  * targets at 1R / 2R / 3R with reward/risk after assumed fees;
  * position size only from explicitly supplied account inputs, within leverage, exposure and aggregate-risk caps;
  * timeframe-specific parameters, vetoes with reason codes, and append-only verifiable storage (migration 0010).

  It never creates a direction, and stops are not guaranteed maximum losses; see [docs/RISK.md](docs/RISK.md).

- **Stage 13 — Backtesting & strategy validation** (done): point-in-time replay of the production signal and risk
  engines on stored data. It provides:
  * a deterministic trade simulation (next-open entries, stop-first on ambiguous bars, gaps, partial exits) with
    assumed optimistic / base / stress costs and funding;
  * one hypothetical account with the Stage 12.5 sizing;
  * chronological training / validation / later segments (the later one is held-out history, NOT an independent
    out-of-sample test) and walk-forward windows;
  * metrics with Wilson and bootstrap intervals, and a counterfactual rule analysis;
  * reproducible, verifiable stored runs (migration 0011).

  See [docs/BACKTESTING.md](docs/BACKTESTING.md). Historical performance does not guarantee future results.

- **Stage 13.5 — Data collection & strategy research** (done): a coverage and quality report (per symbol,
  timeframe and source); a planned, resumable historical collection on top of the existing collectors (dry run, caps,
  stored progress, gap report); the 4H open-interest investigation; factor analysis and pre-registered single-filter
  experiments with a training, then validation, then forward-only out-of-sample protocol.

  **Result: no demonstrated edge.** On 5m / 15m the production rules lose about 0.23 R per trade after assumed costs,
  and no filter survived. See [docs/STRATEGY_RESEARCH.md](docs/STRATEGY_RESEARCH.md).

- **Stage 13.6 — Final strategy research** (done): 4 pre-registered candidate variants (wider stop, confirmation
  entry, strong trend, cost cap), re-simulated on the stored runs under the same protocol. None passed, so the
  current strategy is frozen unchanged and labelled UNVALIDATED. See
  [docs/STRATEGY_RESEARCH.md](docs/STRATEGY_RESEARCH.md) section 10.
- **Stage 14 — Forward testing / paper trading** (done): immutable, hashed strategy versions; forward runs that
  evaluate the frozen version on new market data (point in time, append-only decisions with every NO TRADE reason);
  a SIMULATED portfolio (next-open entries, stop-first, partial take profits, fees, slippage, funding, MAE / MFE,
  equity); a locked, bounded tick with incremental collection; read-only `/paper/*` API and CLI; evaluation
  thresholds (INSUFFICIENT DATA below 100 trades / 30 days). See [docs/FORWARD_TESTING.md](docs/FORWARD_TESTING.md).
- **Stage 14.1 — Forward-test operations and the 15-coin target universe** (in progress): fixed target universe of 15
  OKX USDT perpetuals enabled in stages of 5 / 10 / 15; live public instrument checks (spread, depth, measured
  cost vs assumptions); per-coin readiness under fixed rules and an admission gate; outage backfill, atomic tick
  lock, macro / news refresh, live vs catch-up evaluation, verified backups. See [docs/UNIVERSE.md](docs/UNIVERSE.md).

No real-money trading, no exchange order execution and no Telegram. The system never places orders; paper trading
is SIMULATED.

See [ROADMAP.md](ROADMAP.md) for all stages and [ARCHITECTURE.md](ARCHITECTURE.md)
for the module design.

## Quick start (needs Python 3.12+)

Fastest way (also after a container restart): `scripts/restore_env.sh` - see
[docs/ENVIRONMENT.md](docs/ENVIRONMENT.md) for a step-by-step guide.


```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # optional; the app runs without it
uvicorn app.main:app --reload
```

Then open `http://127.0.0.1:8000/health`:

```json
{"status": "ok", "version": "0.1.0", "app": "AI Futures Analyst Bot", "environment": "development", "database": "not_configured"}
```

Run the tests: `pytest` (they use in-memory/temporary SQLite; no Postgres needed).

## Run with Docker (app + PostgreSQL)

```bash
cp .env.example .env     # then set POSTGRES_PASSWORD in .env
docker compose up --build
```

Compose starts PostgreSQL, applies migrations (`alembic upgrade head`), then starts
the app on `127.0.0.1:8000`. The database port is not published to the host.
`/health` reports `"database": "ok" | "unavailable" | "not_configured"`;
status is `"degraded"` when a configured database is unreachable.

Migrations manually (with `AFA_DATABASE_URL` set): `alembic upgrade head`.

## Configuration and secrets

- All settings are environment variables with the `AFA_` prefix (see `.env.example`).
- Real `.env` files are git-ignored. **Never commit keys or tokens.**
- Secrets are typed as `SecretStr`, so they are masked in `repr()`, logs and
  API responses. Log output also redacts `key=value` secret patterns.

## Market data (Stage 3)

### Data source and limitations

- Source: **Binance USDⓈ-M Futures public REST API** (`https://fapi.binance.com`):
  `/fapi/v1/ping`, `/fapi/v1/time`, `/fapi/v1/exchangeInfo`, `/fapi/v1/klines`.
  No API keys are used or accepted.
- **Regional restriction:** Binance answers HTTP 451 from some regions (this includes the
  cloud environment this project was built in). In that case the system reports
  `regional_restriction`, stores nothing and **does not fall back to another exchange**.
  Run the sync from a server in a permitted region.
- Endpoint details (parameters, row layout, weights) were implemented from knowledge of the
  public API; the official docs could not be fetched at build time. Treat them as
  "needs verification on the first real run".
- The in-progress candle is "provisional" and is never stored as final.
  Final/provisional detection uses this server's clock; keep it NTP-synced
  (`/market/status` shows `clock_skew_ms`).

### How symbols are selected

`AFA_MARKET_SYMBOLS` is only a *requested* list (default: 25 large USDT perpetuals, up to
100 allowed). On every run it is checked against the exchange's real `exchangeInfo`: only
contracts with `contractType=PERPETUAL`, `quoteAsset=USDT`, `status=TRADING` are used.
Everything else is reported with a reason (`not_listed`, `not_trading(status=…)`,
`not_perpetual(…)`, `not_usdt_quoted(…)`). Liquidity is not measured yet; the default list is
a starting point, not a ranking.

### How historical candles are downloaded and stored

Timeframes: `1m 5m 15m 1h 4h 1d` (mapped to Binance intervals in the adapter).
For each symbol × timeframe the service looks at what is already stored inside the lookback
window and downloads only what is missing: older head, interior gaps, newer tail. Requests
are paginated (`AFA_KLINES_PAGE_SIZE`, max 1500), rate-limited by a client-side weight
budget, and retried with exponential backoff on timeouts, network errors, HTTP 429 (honours
`Retry-After`) and 5xx. HTTP 451/418/403/4xx and invalid payloads are not retried. A
regional restriction or IP ban aborts the whole run immediately.

Every candle is validated (finite positive prices, high/low consistent, aligned to the
timeframe in UTC, ≤10 decimals) before storage; invalid data is rejected, never "fixed".
Table `market_candles`: exact `NUMERIC(30,10)` prices/volumes, UTC timestamps,
`is_final`, `source`, `ingested_at`; unique on `(exchange, symbol, timeframe, open_time)`.
Final candles are immutable; re-running is idempotent.

Run a sync (needs `AFA_DATABASE_URL`; run from a permitted region):

```bash
python -m app.market_data.sync                              # configured symbols/timeframes
python -m app.market_data.sync --symbols BTCUSDT --timeframes 1h --lookback-days 7
```

It prints a JSON report (per series: requests, fetched, inserted, duplicates skipped,
remaining gaps, error category) and exits non-zero on any failure.

### API (read-only)

| Endpoint | What it does |
|---|---|
| `GET /market/status` | Live exchange connectivity: `status` `ok`/`unavailable`, `failure_category`, `server_time`, `clock_skew_ms`, `latency_ms`. |
| `GET /market/symbols` | Configured symbols checked against the live listing: `selected` and `unavailable` (with reasons). `503` if the exchange cannot be reached. |
| `GET /market/candles?symbol=BTCUSDT&timeframe=15m&limit=100[&include_provisional=true]` | Stored candles, oldest first, **from the database only**. Numbers are strings (exact decimals). `limit` 1–1500. `422` on bad parameters. |

Error bodies look like `{"error": {"category": "...", "message": "..."}}` with fixed
messages; no URLs, traces or secrets.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `AFA_MARKET_EXCHANGE` | `binance_usdm` | Exchange adapter |
| `AFA_MARKET_BASE_URL` | `https://fapi.binance.com` | API base URL |
| `AFA_MARKET_SYMBOLS` | 25 symbols | Comma-separated requested symbols (max 100) |
| `AFA_MARKET_TIMEFRAMES` | all six | Comma-separated |
| `AFA_HISTORY_LOOKBACK_DAYS` | `{"1m":3,"5m":14,"15m":30,"1h":90,"4h":365,"1d":730}` | JSON; partial overrides allowed |
| `AFA_REQUEST_TIMEOUT_SECONDS` | `10` | Per request |
| `AFA_RETRY_MAX_ATTEMPTS` | `4` | Retries after the first try |
| `AFA_RETRY_BACKOFF_BASE_SECONDS` / `_MAX_SECONDS` | `1` / `30` | Exponential backoff |
| `AFA_RATE_LIMIT_WEIGHT_PER_MINUTE` | `1200` | Client-side budget (exchange limit is higher) |
| `AFA_KLINES_PAGE_SIZE` | `1000` | Candles per request (≤1500) |
| `AFA_DATABASE_URL` | – | Secret; PostgreSQL URL |

### How to interpret failures

| `failure_category` | Meaning | What to do |
|---|---|---|
| `regional_restriction` | HTTP 451, this server's region is blocked | Use a server in a permitted region. Not retried. |
| `ip_banned` | HTTP 418 | Stop; wait for the ban to expire; lower the rate budget. |
| `rate_limited` | HTTP 429 persisted after retries | Lower `AFA_RATE_LIMIT_WEIGHT_PER_MINUTE`. |
| `access_denied` | HTTP 403 | Network/WAF block. |
| `timeout` / `network` | No response / connection failure | Usually transient; retried. |
| `server_error` | HTTP 5xx | Exchange-side; retried. |
| `http_error` | Other 4xx (e.g. invalid symbol) | Check the symbol/parameters. |
| `malformed_response` | Payload failed validation | Nothing stored; investigate. |

### Tests

`pytest` runs everything offline with mocked exchange responses and SYNTHETIC candles
(source label `synthetic_test_fixture`; see `tests/fixtures/README.md`). Database tests run
on SQLite, and also on PostgreSQL when `AFA_TEST_DATABASE_URL` is set (CI does this).
CI (`.github/workflows/ci.yml`) runs the tests, checks migrations, builds the Docker image
and smoke-tests `docker compose`. It needs no secrets.

## OKX (Stage 3.1)

Second data source, independent from Binance. Both can be used at the same time; data is
kept apart by the `exchange` column (`binance_usdm` / `okx`) in `market_candles`, whose
unique key is `(exchange, symbol, timeframe, open_time)`.

- **API:** official public REST domain `https://www.okx.com`, no keys (none are created,
  requested or accepted). Public data only; please follow OKX's API terms and rate limits.
- **Real-API facts** (checked on 2026-11-27, HTTP 200 from the build environment): all of
  `/public/instruments`, `/market/tickers`, `/market/candles`, `/public/funding-rate`,
  `/public/open-interest`, plus `/market/history-candles`, `/public/mark-price`,
  `/market/index-tickers`, `/public/time`.
- **Symbols** are OKX instrument ids, e.g. `BTC-USDT-SWAP`. The universe comes from the live
  instrument list and keeps only `state=live`, `ruleType=normal`, linear USDT swaps whose
  `instCategory` is crypto. Tokenized stocks (`AAPL-USDT-SWAP`) and commodities
  (`XAU-USDT-SWAP`) are reported as `not_crypto(...)`, inverse swaps as `not_usdt_quoted(...)`.
- **Candles:** `1m 5m 15m 1H 4H 1Dutc` (the daily bar is `1Dutc`; plain `1D` opens at
  16:00 UTC). Volume is stored in base-asset units (comparable with Binance), not contracts.
  OKX flags each candle `confirm=1` (closed) or `0` (forming); forming candles are treated
  as provisional exactly like Binance's. OKX candles carry no trade count (`null`).
  History is paged backwards (`after`): `/market/candles` (≤300 rows/request) then
  `/market/history-candles` (≤100 rows/request).
- **Errors:** OKX reports many errors with HTTP 200 and a non-zero `code` in the body; these
  are mapped to the same failure categories (e.g. `50011` → `rate_limited`, retried;
  `51001` → `http_error`). HTTP 451/403/418/429/5xx map as for Binance.
- **Extra data** (adapter methods, not stored in the database yet): `fetch_ticker`,
  `fetch_tickers`, `fetch_funding_rate`, `fetch_open_interest`, `fetch_mark_price`
  (mark + index price).

Using it:

```bash
python -m app.market_data.sync --exchange okx                       # configured OKX symbols
python -m app.market_data.sync --exchange okx --symbols BTC-USDT-SWAP --timeframes 15m --lookback-days 30
# GET /market/status?exchange=okx
# GET /market/symbols?exchange=okx
# GET /market/candles?exchange=okx&symbol=BTC-USDT-SWAP&timeframe=15m&limit=100
```

Without the `exchange` parameter the endpoints behave as before (default
`AFA_MARKET_EXCHANGE`, i.e. Binance). Settings: `AFA_OKX_BASE_URL`, `AFA_OKX_SYMBOLS`,
`AFA_OKX_RATE_LIMIT_REQUESTS_PER_2S` (default 8; OKX allows 10–40 per 2 s depending on the
endpoint); timeout, retry and backoff settings are shared with Binance.

## Real-time stream (Stage 4)

Market data only: public OKX WebSocket, **no API keys**, no orders.

### What it does

* Connects to `wss://ws.okx.com/ws/v5/public` (tickers) and `wss://ws.okx.com/ws/v5/business`
  (candles; OKX serves candle channels on the *business* endpoint).
* The instrument list comes from the live OKX instrument list (active, USDT, crypto swaps);
  unavailable ones are reported and never subscribed.
* Confirmed candles (`confirm=1`) are written to `market_candles` (`source=okx_ws_v5`).
  Still-forming candles are kept in memory and in the status snapshot only, so the database
  receives one write per closed candle, not one per update.
* A status snapshot (health, subscriptions, freshness, reconnects, last tickers) is written
  to the `stream_snapshots` table every few seconds; the API/CLI read it.

### Running it

Normal (recommended): **one separate process**.

```bash
export AFA_DATABASE_URL=postgresql+psycopg://...   # then apply migrations: alembic upgrade head
export AFA_STREAM_SYMBOLS=BTC-USDT-SWAP,ETH-USDT-SWAP AFA_STREAM_TIMEFRAMES=1m,5m
python -m app.market_data.stream run        # stop with Ctrl-C / SIGTERM (graceful)
python -m app.market_data.stream status     # health JSON
python -m app.market_data.stream latest --symbol BTC-USDT-SWAP
# Docker:  docker compose --profile stream up --build
```

Embedded (optional): `AFA_STREAM_ENABLED=true AFA_STREAM_EMBEDDED=true` starts the stream
inside the FastAPI process and stops it on shutdown.

| Endpoint | Meaning |
|---|---|
| `GET /market/stream/status?exchange=okx` | `health`, `reasons`, connections, subscriptions, `monitored_instruments`, `reconnect_count`, `last_error`, `last_message_at`, `last_ticker_at`, `last_confirmed_candle`, `uptime_seconds`, `data_age_seconds`, recovery state, counters |
| `GET /market/stream/latest?exchange=okx[&symbol=BTC-USDT-SWAP]` | latest tickers and still-forming candles, each with `age_seconds` |

Start/stop are intentionally **not** HTTP endpoints (the app has no authentication yet);
use the process, the CLI, your supervisor (`docker compose`, systemd) or the embedded setting.

`health` values: `healthy` (all connections up, all subscriptions acknowledged, ticker **and**
candle data newer than `AFA_STREAM_STALE_AFTER_SECONDS`), `stale` (connected but data stopped),
`degraded` (some connection/subscription missing), `disconnected`, `down` (the snapshot is no
longer updated, i.e. the process is dead or hung), `standby`, `stopping`, `stopped`,
`not_running`. A connection that is up but silent is never reported `healthy`.

### Deployment architecture and multi-process limitation

Exactly one stream per exchange must run. Every instance takes a PostgreSQL **advisory lock**
before connecting; additional instances (a second `run`, or several uvicorn workers in embedded
mode) stay in `standby` and retry every `AFA_STREAM_LOCK_RETRY_SECONDS`, so a crashed leader is
replaced automatically. Limits: the guarantee needs PostgreSQL (on SQLite it only holds within
one process); if the leader's database connection drops, it stops itself (`lock_lost`) so it
cannot run twice; embedded mode with several workers works but gives no control over which
worker streams, so prefer the separate process.

### Reconnection and data recovery

* Backoff `1s, 2s, 4s … AFA_STREAM_RECONNECT_MAX_SECONDS` with jitter; reset only after a
  connection stayed up for `AFA_STREAM_STABLE_AFTER_SECONDS`. OKX allows 3 connection
  requests/s per IP and 480 subscribe requests/hour per connection; subscriptions are sent in
  batches of 20.
* Heartbeat per OKX protocol: after `AFA_STREAM_HEARTBEAT_SECONDS` of silence the text frame
  `ping` is sent; no reply (`pong`) within another interval means the link is dead and it
  reconnects. OKX itself drops connections that are silent for 30 s.
* After every reconnect all subscriptions are re-sent (acks are tracked), and the OKX
  service-upgrade notice (code 64008) triggers a planned reconnect.
* **Gap recovery:** after every (re)connect and whenever a gap is detected (a jump of more than
  one bar between confirmed candles, or a bar that started without the previous one being
  confirmed, or a failed database write) the missing closed candles are re-downloaded through
  the existing OKX REST adapter (last `AFA_STREAM_RECOVERY_MAX_CANDLES` bars per series),
  validated and saved. Already stored candles are never re-downloaded, overwritten or
  duplicated; failed recoveries are retried with backoff. The disconnect period is recorded in
  `last_disconnect` (`from`, `to`, `duration_seconds`).
* Whichever source stores a closed candle first wins (`okx_ws_v5` or `okx_rest_v5`); stored
  final candles are immutable.

### Troubleshooting

| Symptom | Meaning / action |
|---|---|
| `health: not_running` | no stream ever wrote a snapshot: start `python -m app.market_data.stream run` |
| `health: down` | snapshot older than 3 × `AFA_STREAM_SNAPSHOT_INTERVAL_SECONDS` (min 10 s): process dead or hung; restart it |
| `health: standby` | another instance holds the lock; this is normal for the second instance |
| `health: stale` | connected but no ticker/candle data within the threshold: check `last_error`, the exchange status; very illiquid instruments can legitimately be quiet - raise `AFA_STREAM_STALE_AFTER_SECONDS` |
| `last_error: handshake_rejected(http=…)` | the WebSocket upgrade was refused (region/network block) |
| `last_error: connect_timeout` / `network(...)` | cannot reach `ws.okx.com:443`; check firewall/proxy |
| `last_error: heartbeat_timeout` | connection silent and unanswered; reconnects automatically |
| `subscriptions.failed` not empty | OKX rejected a subscription (e.g. code 60018, unknown instrument) |
| `counters.malformed` growing | frames that failed validation were dropped; investigate if it is not ~0 |
| `recovery.last_error` set | REST recovery is failing (see failure categories above); it keeps retrying |

Limitations: only OKX is streamed (Binance is blocked in the build region); the status is
written every `AFA_STREAM_SNAPSHOT_INTERVAL_SECONDS`, so `/market/stream/latest` is a
snapshot, not a tick-by-tick feed; WebSocket candles for illiquid instruments update only when
trades occur.

## Analysis (Stage 5)

```bash
curl 'http://127.0.0.1:8000/analysis/okx/BTC-USDT-SWAP?timeframes=15m,1h,4h,1d'
```

Computes indicators, trend / volatility / volume states, swing structure, historical
support/resistance zones, range events and multi-timeframe agreement from **stored, closed**
candles (populate them first with `python -m app.market_data.sync` or the stream). Results are
descriptive (`BULLISH_TREND`, `HIGH_VOLATILITY`, `INSUFFICIENT_DATA`, ...), never buy/sell
signals. Formulas, warm-up periods, algorithms and limitations: [docs/ANALYSIS.md](docs/ANALYSIS.md).

## Market scanner (Stage 6)

```bash
python -m app.scanner run --max-symbols 20        # read-only scan of OKX USDT perpetuals
python -m app.scanner results --limit 10
curl -X POST http://127.0.0.1:8000/scanner/run    # or via the API (409 if a scan runs)
curl 'http://127.0.0.1:8000/scanner/results?limit=10'
```

The universe comes from the exchange's live instrument list (active USDT crypto perpetuals only,
every exclusion reason recorded). Stored candles are analysed with the Stage 5 engine; missing
data is filled via REST within a per-scan budget and the shared rate limiter. Results contain
descriptive conditions and an attention score with every component explained. Instruments with
partial history / unconverged indicators are listed in a separate PRELIMINARY ranking
(`/scanner/results?status=PRELIMINARY`), never mixed into the main one. Details, formulas,
settings and limitations: [docs/SCANNER.md](docs/SCANNER.md).

> **Security:** the API has no authentication yet. Run it only on localhost (docker-compose binds
> `127.0.0.1:8000`) or behind a reverse proxy that authenticates callers - never expose it
> directly to the internet. `POST /scanner/run` can only lower the configured scan limits.

## Derivatives: funding rates (Stage 7.1)

```bash
export AFA_DERIVATIVES_ENABLED=true                       # collection is off by default
python -m app.derivatives funding-current --symbols BTC-USDT-SWAP,ETH-USDT-SWAP
python -m app.derivatives funding-history --symbols BTC-USDT-SWAP --days 7
python -m app.derivatives funding-latest --symbols BTC-USDT-SWAP
curl 'http://127.0.0.1:8000/derivatives/funding/okx/BTC-USDT-SWAP?kind=settled'
```

Public OKX data, no keys, manual one-shot runs. Predicted (current) and settled funding rates are
stored separately with their real funding interval (8 h, 4 h, 1 h, ... - never assumed) and
lookahead-safe timestamps. Statistics are descriptive, not signals. Details:
[docs/DERIVATIVES.md](docs/DERIVATIVES.md).

## Derivatives: open interest (Stage 7.2)

```bash
export AFA_DERIVATIVES_ENABLED=true                       # collection is off by default
python -m app.derivatives oi-current --symbols BTC-USDT-SWAP,ETH-USDT-SWAP
python -m app.derivatives oi-backfill --symbols BTC-USDT-SWAP --period 1H --days 2
python -m app.derivatives oi-analytics --symbols BTC-USDT-SWAP --timeframe 1H --days 2
curl 'http://127.0.0.1:8000/derivatives/open-interest/okx/BTC-USDT-SWAP?timeframe=1H'
```

Public OKX data, no keys, manual one-shot runs. Contracts, coin and the exchange's USD value are
stored separately as published (never converted into each other). Current snapshots and every bar
size (1H, 1D, 1Dutc, ...) are separate series, and the still-open bar is provisional. Analytics are
descriptive, not signals. Details: [docs/DERIVATIVES.md](docs/DERIVATIVES.md).

## Derivatives: long/short ratios (Stage 7.3)

```bash
export AFA_DERIVATIVES_ENABLED=true                       # collection is off by default
python -m app.derivatives ls-current --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --period 5m
python -m app.derivatives ls-backfill --symbols BTC-USDT-SWAP --period 1H --days 2
python -m app.derivatives ls-analytics --symbols BTC-USDT-SWAP --dataset top_positions
curl 'http://127.0.0.1:8000/derivatives/long-short/okx/BTC?dataset=currency_accounts&timeframe=1D'
```

Public OKX data, no keys, manual one-shot runs. There are four different statistics, stored as
separate series and never combined:
* the account ratio of a contract;
* the top-trader account ratio;
* the top-trader position-size ratio;
* the currency-level account ratio.
The exchange ratio is stored as published. Shares are calculated only for display and labelled as
such. Analytics are descriptive, not signals. Details: [docs/DERIVATIVES.md](docs/DERIVATIVES.md).

## Derivatives: liquidations (Stage 7.4)

```bash
export AFA_DERIVATIVES_ENABLED=true                       # collection is off by default
python -m app.derivatives liquidations-start --duration 600   # foreground; Ctrl+C stops it
python -m app.derivatives liquidations-analytics --symbols BTC-USDT-SWAP --hours 24
python -m app.derivatives liquidations-status
curl 'http://127.0.0.1:8000/derivatives/liquidations/okx/BTC-USDT-SWAP?hours=24'
```

OKX's public liquidation WebSocket is a **sample, not all liquidations**. Events are lost while
disconnected, and there is no backfill. Sizes stay in contracts per instrument, the bankruptcy
price is not a fill price, and coverage and gaps are shown with every result. Not a signal.
Details: [docs/DERIVATIVES.md](docs/DERIVATIVES.md).

## Derivatives: horizon analytics and overview (Stage 7.5)

```bash
curl 'http://127.0.0.1:8000/derivatives/open-interest/okx/BTC-USDT-SWAP/changes?timeframe=1H&unit=coin'
curl 'http://127.0.0.1:8000/derivatives/long-short/okx/BTC-USDT-SWAP/changes?dataset=accounts&timeframe=1H'
curl 'http://127.0.0.1:8000/derivatives/funding/okx/BTC-USDT-SWAP/changes?kind=settled'
curl 'http://127.0.0.1:8000/derivatives/liquidations/okx/BTC-USDT-SWAP/windows'
curl 'http://127.0.0.1:8000/derivatives/price-oi/okx/BTC-USDT-SWAP/changes?timeframe=1H'
curl 'http://127.0.0.1:8000/derivatives/overview/okx/BTC-USDT-SWAP?as_of=2026-11-29T18:00:00Z'
python -m app.derivatives overview --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --as-of 2026-11-29T18:00:00Z
```

Read-only and computed from the stored data on request (collect it first with the commands above).
Horizons are fixed at 1h, 4h and 24h; every result is as known at `as_of` (timezone required, never
in the future) and carries its own status, reason and coverage - nothing is interpolated or filled.
Price is compared with open interest only on verified candle mappings (`1H`, `4H`, `1Dutc`; OKX `1D`
is UTC+8 and UNALIGNED). The overview shows the five components side by side with no combined score;
a failing component is reported with its error and does not affect the others. The `overview`
command prints the same JSON as the route. Not a signal. Details:
[docs/DERIVATIVES.md](docs/DERIVATIVES.md).

## News intelligence (Stage 8)

```bash
alembic upgrade head                                   # migration 0006: news tables
export AFA_NEWS_ENABLED=true                           # collection is off by default
python -m app.news fetch                               # the six approved sources, once
python -m app.news sources                             # sources, terms, collection state and health
python -m app.news list --symbol BTC --hours 24        # news known now
python -m app.news summary --symbol BTC-USDT-SWAP      # 1h / 4h / 24h summary of one instrument
curl 'http://127.0.0.1:8000/news/items?symbol=BTC&hours=24'
curl 'http://127.0.0.1:8000/news/instrument/okx/BTC-USDT-SWAP/summary?as_of=2026-11-29T18:00:00Z'
```

Only official sources whose access and terms were verified are collected; article pages are never fetched
and only titles, short summaries and links are stored. Categories, symbols, scores (0-100) and direction come
from fixed rules and show their evidence; direction is `unknown` unless an explicit event rule applies (e.g. an
OKX delisting names the asset), and nothing is a price prediction or a signal. Results are as known at
`as_of` (when this bot first saw an item). OKX announcements depend on the collector's IP region. Details,
sources, licensing and limitations: [docs/NEWS.md](docs/NEWS.md).

## Macro calendar & event risk (Stage 9)

```bash
alembic upgrade head                                   # migration 0007: macro tables
export AFA_MACRO_ENABLED=true                          # collection is off by default
python -m app.macro fetch                              # Fed calendar + FOMC target range changes, once
python -m app.macro sources                            # sources, terms, health and the unavailable sources
python -m app.macro upcoming --hours 168               # medium+ importance events in the next 7 days
python -m app.macro risk --as-of 2026-11-30T22:00:00Z  # event risk at one instant
curl 'http://127.0.0.1:8000/macro/events?importance=high,critical'
curl 'http://127.0.0.1:8000/macro/risk?as_of=2026-11-30T22:00:00Z'
```

Only verified official sources are collected (the Fed's calendar.json and openmarket.htm); CPI, payrolls, GDP,
PCE, claims and ISM have no accessible verified source here and are documented as unavailable, never scraped.
Times are converted from US Eastern with exact DST handling; every result is as known at `as_of`. Risk windows
(before / during / after an event, per importance, FOMC overridden) give `market_risk` and
`crypto_volatility_risk` with every component and basis; direction is always `unknown`. `/macro/risk` is a
versioned contract for later stages. Not a signal. Details: [docs/MACRO.md](docs/MACRO.md).

## AI analyst (Stage 10)

```bash
alembic upgrade head                                   # migration 0008: AI tables
python -m app.ai_analyst status                        # configuration, 24 h budget use, credentials (names only)
python -m app.ai_analyst classify-news --dry-run       # the exact requests; nothing is sent
export AFA_AI_ENABLED=true AFA_AI_API_KEY=...          # model requests are off by default
python -m app.ai_analyst classify-news --limit 10      # classify recent news within the cost limits
python -m app.ai_analyst commentary --symbol BTC-USDT-SWAP
curl 'http://127.0.0.1:8000/ai/news/classifications?agreement=disagree'
curl 'http://127.0.0.1:8000/ai/commentary/okx/BTC-USDT-SWAP'
```

Claude (default `claude-opus-5-5`) classifies Stage 8 news next to the deterministic rule analysis and writes
descriptive commentary on one instrument from the Stage 7.5 overview, the Stage 8 news summary and the Stage 9 macro
risk at one `as_of` (each component isolated). Outputs are validated (JSON schema + Pydantic), rejected if they
contain trade instructions, price predictions or probability claims, and checked against their inputs; every request
is stored with its tokens and estimated cost and admitted only within per-run, size, daily-token and daily-cost
limits. The API is read-only and never calls the model; outputs are visible from their creation time. No trading
authority, not a signal. Details: [docs/AI_ANALYST.md](docs/AI_ANALYST.md).

## Signals & scoring (Stages 11-12)

```bash
alembic upgrade head                                   # migration 0009: signals table
python -m app.signals rules                            # weights, cautions, thresholds (rules signal-rules-1)
python -m app.signals generate --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --timeframe 1H   # score the stored data now
python -m app.signals latest                           # newest signal per instrument and timeframe
python -m app.signals explain 1                        # factors, risks, NO TRADE reasons
python -m app.signals verify 1                         # re-compute from the stored inputs
python -m app.signals generate --symbols BTC-USDT-SWAP --timeframe 5m   # Stage 12 (also 15m): EXPERIMENTAL
python -m app.signals rules --timeframe 15m            # the short-timeframe rules (signal-rules-intraday-1)
curl 'http://127.0.0.1:8000/signals/latest?timeframe=1H'
curl 'http://127.0.0.1:8000/signals/1/explanation'
```

Technical (Stage 5 on candles closed by `as_of`), derivatives (Stage 7.5 price vs open interest) and news (Stage 8
rule directions) give a weighted directional score over the components that are available (missing ones are excluded
and lower `coverage`, never counted as 0). Crowded funding or long/short, RSI extremes, high volatility, an elevated
macro risk and high-importance AI news (AI is caution-only) reduce it. NO TRADE when a required component is missing
or stale, coverage, agreement or quality is too low, a strong component opposes the direction, the score is below the
threshold, or the macro event risk is high or unknown. Every signal stores its inputs, parameters and rules version;
`verify` re-computes it. The API is read-only; generation is a CLI operation reading the database only. The score is
not a probability or an expected return; nothing is traded. Details: [docs/SIGNALS.md](docs/SIGNALS.md).

**Short timeframes (Stage 12, experimental until validated by Stage 13 backtesting).** `--timeframe 5m` / `15m` (API
`timeframe=5m` / `15m`) use separate rules, `signal-rules-intraday-1`. The signal timeframe's trend and momentum count
together with the trends of the context timeframes (5m: 15m / 1h / 4h; 15m: 1h / 4h), each from its own closed
candles. One of 1h / 4h against the signal is a penalised `countertrend`; both against block it. High volatility, low
volume, a breakout without volume, crowding and RSI extremes reduce the score. Elevated event risk, missing or stale
data, and an ATR below 2 x the assumed round-trip fee (10 bp, configuration, not measured) give NO TRADE. Spread and
slippage are not measured (no order-book data); every result says `validated_against_execution_costs: false`. Stage
7.5 price vs open interest is not verified below 1H, so derivatives are unavailable at 5m / 15m (coverage 0.75), never
replaced by hourly data. The 1H / 4H rules and results are unchanged.

## Risk management (Stage 12.5)

```bash
alembic upgrade head                                   # migration 0010: risk_assessments table
python -m app.risk rules --timeframe 1h                # parameters, caution multipliers, formulas (risk-rules-1)
python -m app.risk assess 12                           # stop, targets, vetoes for stored signal 12 (no size)
python -m app.risk assess 12 --equity 10000 --risk-percent 0.5 --leverage 2 --dry-run   # with a size, store nothing
python -m app.risk explain 3                           # how the stop, targets and size were derived
python -m app.risk verify 3                            # re-compute from the stored snapshot
curl 'http://127.0.0.1:8000/risk/signals/12'
```

The risk engine evaluates an existing signal and never creates a direction. Its decisions:

* `APPROVED`;
* `REDUCED`: a caution, or the size capped;
* `REJECTED`: every veto listed with a code and an explanation;
* `NO_TRADE`: the signal is NO TRADE.

How the levels and size are derived:

* **Stop:** the wider of a timeframe-specific ATR multiple and a buffer beyond the recent swing, when that swing is
  within 3 ATR. It is rounded away from the entry and must lie within the timeframe's stop limits.
* **Targets:** ratios of the stop distance, rounded toward the entry. The best reward/risk after the ASSUMED fees must
  reach 1.5.
* **Position size:** computed only when account equity and risk % are supplied:
  `equity x risk % / (stop distance + fee per unit)`, reduced by cautions and capped by exposure, leverage and
  aggregate risk, then rounded down to the lot size. Leverage changes the margin, not the risk.

**Vetoes** cover:

* a NO TRADE, unverifiable, low-quality or stale signal;
* stale or incomplete data, a missing entry or ATR, excessive volatility;
* stop distance, reward/risk, macro event risk (or unknown), excessive funding;
* a size that cannot be computed safely.

Spread, slippage and liquidity are not measured. Every parameter is an editorial default, not backtested. Details,
formulas and a hypothetical example: [docs/RISK.md](docs/RISK.md).

## Backtesting (Stage 13)

```bash
alembic upgrade head                                   # migration 0011: backtest tables
python -m app.backtesting run --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --timeframes 1H,15m \
    --start 2026-11-03T00:00:00Z --end 2026-12-01T12:00:00Z \
    --in-sample-end 2026-11-17T00:00:00Z --validation-end 2026-11-24T00:00:00Z \
    --instrument BTC-USDT-SWAP=0.01,0.01,0.01,0.1 --instrument ETH-USDT-SWAP=0.1,0.01,0.01,0.01
python -m app.backtesting metrics 1 --segment out_of_sample   # the later held-out period (NOT independent OOS)
python -m app.backtesting analysis 1                   # what each rule did (counterfactual, in R)
python -m app.backtesting verify 1 --replay            # integrity + re-run compared by hash
curl 'http://127.0.0.1:8000/backtests/runs/1/metrics?scenario=stress'
```

**Decisions** come from the production readers and engines at each bar close, using only data known then:

* closed candles, derivatives by availability, news by first sighting, macro revisions by when they were seen;
* AI disabled by default;
* the macro calendar is unknown before collection started (`macro_mode`, documented).

**Outcomes** are simulated afterwards:

* market entries at the next open;
* stop-first when a bar touches both levels (unless 5m bars resolve it), gaps at the open, partial exits at the
  targets, time and end-of-period exits;
* fees, spread, slippage and funding as stated assumptions in three scenarios.

**Results:**

* shown before and after costs, per chronological segment (each with its own hypothetical account);
* sample-size warnings, intervals and a cost sensitivity table;
* the production signal and risk tables are never written.

Details, methodology and how to read the results: [docs/BACKTESTING.md](docs/BACKTESTING.md).

## Data collection & strategy research (Stage 13.5)

```bash
alembic upgrade head                                   # migration 0012: collection_runs, research_experiments
python -m app.research coverage --summary              # spans, missing bars, gaps, outliers per symbol / series
python -m app.research collect --symbols BTC-USDT-SWAP --candles 15m=100 --open-interest 4H=90 --dry-run
AFA_DERIVATIVES_ENABLED=true python -m app.research collect ...   # capped, resumable: collect --resume ID
python -m app.research oi-check --symbol BTC-USDT-SWAP --days 60  # 4H open interest derived from 1H vs native
python -m app.research factors 7 --segment in_sample   # outcomes by side, score, regime, volatility, exit, holding
python -m app.research experiments 7                   # pre-registered one-variable filters, verdicts stored
curl 'http://127.0.0.1:8000/research/experiments?run_id=7'
```

**Collection.**

* The existing collectors are driven by a capped, validated plan with a dry run, per-item progress, resume and a gap
  report.
* Nothing is fabricated or filled, and stored final rows are never rewritten.

**Experiments.**

* Each experiment changes one variable, with a parameter fixed in advance.
* It must pass training (n >= 30, at least +0.10 R, positive under stress costs), then validation. Only a frozen
  survivor gets a forward-only out-of-sample evaluation.

**Current result:** no measurable edge, no surviving filter, nothing frozen. Details and every result, including
the failures: [docs/STRATEGY_RESEARCH.md](docs/STRATEGY_RESEARCH.md).

## Forward testing / paper trading (Stage 14) — SIMULATED

```bash
alembic upgrade head                                   # migration 0013: strategy versions, forward runs, paper tables
python -m app.paper_trading freeze forward-candidate-1 # immutable, hashed configuration (UNVALIDATED)
python -m app.paper_trading start forward-candidate-1  # decisions for bar closes after now
AFA_DERIVATIVES_ENABLED=true python -m app.paper_trading tick        # run every 5 minutes (cron / systemd)
python -m app.paper_trading status                     # verdict, metrics, health; also GET /paper/status
python -m app.paper_trading evaluation 1               # INSUFFICIENT DATA until 100 trades and 30 days
```

**What a tick does.**

* It collects incrementally, then records a point-in-time decision for every new bar close of the frozen version,
  including NO TRADE with its reasons.
* It simulates positions on stored bars (next-open entry, stop-first, partial take profits, fees, slippage,
  funding) and keeps a simulated account.

**Guarantees.**

* Everything is append-only and verified against the version hash; a changed strategy is a new version and a new
  run.
* No order is ever placed and no trading credential is used. Results are hypothetical and never real profits.
* Details: [docs/FORWARD_TESTING.md](docs/FORWARD_TESTING.md).
