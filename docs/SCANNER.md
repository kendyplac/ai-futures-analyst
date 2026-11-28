# Market scanner (Stage 6)

Read-only market **discovery and ranking**. The scanner finds which USDT perpetual swaps have
valid data and pronounced descriptive conditions (trend, volatility, volume, structure). It does
**not** produce trading signals, entries, exits or position sizes, and its score is **not** a
probability of profit, a prediction accuracy or a profitability measure.

## Architecture

```
POST /scanner/run  |  python -m app.scanner run  |  periodic loop (AFA_SCANNER_ENABLED)
        |
ScannerService.start ── in-process busy flag + PostgreSQL advisory lock ("one scan per exchange")
        |                cooldown for manual runs; leftover 'running' rows -> failed; new run row
        |                (any failure here releases both guards and is re-raised)
        v
UniverseService.get (cached AFA_SCANNER_UNIVERSE_TTL_SECONDS)
   list_contracts (1 request) + fetch_tickers (1 batched request, OKX) -> eligible + excluded reasons
        v
selection: include/exclude lists, liquidity filter, max_symbols (most liquid first)
        v
per-scan ThreadPoolExecutor(max_workers=AFA_SCANNER_MAX_CONCURRENCY) fed by as many asyncio workers
   each instrument runs under a CancelToken (child of the scan token); lock watcher checks the
   advisory lock every AFA_SCANNER_LOCK_CHECK_SECONDS
   per timeframe: stored candles -> (only if missing/stale, budget left, breaker closed) REST fill
   via the existing rate-limited adapter -> build_series -> analyze_series (Stage 5)
   -> compare_timeframes -> derive_conditions -> eligibility -> score_instrument
   -> CANDIDATE (main ranking) or PRELIMINARY (separate ranking)
        v
executor shutdown (every thread of the scan has ended) -> summary + results -> scanner_runs (JSON)
        -> only now the advisory lock and the busy flag are released; GET /scanner/* read the runs
```

Code: `app/scanner/` - `universe.py`, `conditions.py`, `ranking.py`, `service.py`, `api.py`,
`__main__.py`. Indicator maths is **not** duplicated: everything comes from
`app/technical_analysis` (Stage 5); the only extra number, the volatility change ratio, uses the
Stage 5 `atr()` function.

## Instrument universe

Retrieved from the exchange on every refresh, never hardcoded. OKX: `/api/v5/public/instruments
?instType=SWAP` - dated futures, options and spot are not even requested. An instrument is
eligible only if all of these hold (otherwise the reason is recorded):

| Check | Exclusion reason |
|---|---|
| perpetual contract | `not_perpetual(...)` (dated/delivery futures) |
| USDT-margined | `not_usdt_quoted(...)` (inverse/coin-margined) |
| crypto underlying (OKX `instCategory`) | `not_crypto(asset_class=equity|commodity|...)` (tokenized stocks, commodities) |
| live / trading, normal rules | `not_trading(status=...)` |
| id format `BASE-USDT-SWAP` (OKX) / `BASEUSDT` (Binance) | `invalid_symbol_format` |
| base asset present and consistent with the id | `invalid_base_asset`, `metadata_mismatch(...)` |

Live result (2026-11-27): OKX listed 554 swaps; 289 eligible; 250 excluded as non-crypto, 15 as
not USDT-margined. Liquidity = 24h base volume × last price from one batched ticker request
(approximate USDT turnover). Binance is compatible (`AFA_SCANNER_EXCHANGE=binance_usdm`, its
adapter lists contracts) but has no ticker call yet, so its liquidity is unknown; it is also
region-blocked from the build environment.

## Data handling

1. Stored candles are used first (`AFA_SCANNER_CANDLES` per timeframe, closed candles only).
2. A series that is missing, shorter than `AFA_SCANNER_MIN_CANDLES` or older than
   `AFA_SCANNER_MAX_STALENESS_BARS` is filled via REST **only if** `AFA_SCANNER_FILL_MISSING` and
   the per-scan budget `AFA_SCANNER_MAX_FILL_SERIES` allows; `AFA_SCANNER_FILL_CANDLES` (default
   300 = one OKX request) are requested. Fills are idempotent and never overwrite closed candles.
3. Failures are per instrument (`FILL_FAILED(1h: rate_limited)`), the scan continues with the stored
   data. Further fills stop for the rest of the scan (`rest_fill_blocked`, later series get
   `FILL_SKIPPED(...: blocked: ...)`) on a regional block or IP ban, after
   `AFA_SCANNER_FILL_MAX_CONSECUTIVE_FAILURES` (default 3) failed fills in a row - timeouts, 5xx,
   rate limits, any exchange error (`circuit_open(3 consecutive fill failures, last: timeout)`) -
   or when the scan lost its lock. A successful fill resets the count; every scan starts with a
   closed breaker. `rest_fill_failures` counts failed fills. Stored data is still analysed.

Note: 300 filled candles are enough for every indicator except EMA 200 (needs 661); such
instruments are analysed but only appear in the **PRELIMINARY** ranking (below). The scanner does
not raise the request volume by itself; set `AFA_SCANNER_FILL_CANDLES=700` (about 3 requests per
series) or keep longer history in the database (REST sync / stream) to get them into the main ranking.

## Eligibility for ranking

Read from the primary timeframe (`AFA_SCANNER_PRIMARY_TIMEFRAME`). Excluded (never ranked) when:
`no_data`, `analysis_error`, `insufficient_history(n < min)`, `stale_data(age bars > max)`,
`insufficient_data_for_trend` (unconverged EMA 50 etc.), `volatility_below_min` /
`volatility_above_max` / `volatility_unknown` (only when ATR filters are set),
`no_allowed_condition` (only when allowed conditions are set). Before analysis:
`not_in_include_list`, `in_exclude_list`, `below_min_quote_volume_24h`, `liquidity_unknown`
(only when the liquidity filter is on). `NOT_SELECTED` = eligible but beyond `max_symbols` -
not analysed, not ranked.

## Main ranking and PRELIMINARY ranking

An eligible instrument whose **every analysed timeframe** has enough history for all indicators
to converge (EMA 200: 661 candles) is a `CANDIDATE` and gets `rank` in the **main ranking**.
Otherwise it is `PRELIMINARY`: analysed and scored, but ranked separately (`preliminary_rank`,
`rank` = null, `summary.top_preliminary`), with `preliminary_reasons` such as
`partial_history(1h: 300 < 661 candles)`, `indicators_not_converged(4h)`,
`insufficient_history(1d: 40 candles)` or `no_data(1d)`. The two rankings are never mixed:
`GET /scanner/results` returns the main ranking by default, `?status=PRELIMINARY` the other one.

## Conditions (observations only)

| Group | Condition | Rule (primary timeframe) |
|---|---|---|
| trend | `BULLISH_TREND`, `BEARISH_TREND`, `SIDEWAYS` | Stage 5 trend classification |
| | `STRONG_TREND` | directional trend and ADX >= 25 |
| | `TIMEFRAMES_ALIGNED` / `TIMEFRAMES_CONFLICTING` | Stage 5 multi-timeframe agreement (stale timeframes excluded) |
| volatility | `HIGH_VOLATILITY`, `LOW_VOLATILITY` | Stage 5 ATR percentile state |
| | `VOLATILITY_EXPANSION` / `VOLATILITY_CONTRACTION` | ATR(14) now / 20 candles ago >= 1.5 / <= 0.667 (both converged) |
| volume | `VOLUME_EXPANSION`, `VOLUME_CONTRACTION` | Stage 5 volume state (last 5 vs previous 20) |
| | `ABNORMAL_RELATIVE_VOLUME` | last candle volume >= 3 × its 20-candle average |
| structure | `RECENT_BREAKOUT_UP` / `_DOWN` | Stage 5 range event (close outside the 20-candle range) |
| | `NEAR_SUPPORT` / `NEAR_RESISTANCE` | nearest historical zone within 1 ATR (past reactions, not guaranteed) |
| | `CONSOLIDATION` | Stage 5 consolidation |
| | `EXPANDING_RANGE` | higher swing high + lower swing low |

## Ranking ("attention score")

```
score = 100 × Σ(weight_i × component_i) / Σ weight_i × quality_factor        (0..100)
```

| Component (0..1) | Default weight | Formula |
|---|---|---|
| `trend_strength` | 0.25 | (ADX − 20)/30 clamped, only for a bullish/bearish trend |
| `trend_consistency` | 0.15 | \|trend vote score\| / 3, only for a bullish/bearish trend |
| `timeframe_agreement` | 0.20 | aligned trend 1.0, mixed 0.25, sideways/conflicting/insufficient 0 |
| `relative_volume` | 0.15 | (last-5 / previous-20 volume − 1)/2 clamped |
| `volatility` | 0.10 | \|ATR percentile − 50\| / 50 (unusually high **or** low) |
| `structure` | 0.15 | recent range event 1.0; else 1 − distance to the nearest zone in ATR (≤ 1 ATR); else consolidation 0.5; else 0 |

`quality_factor` (≤ 1, multiplicative; data problems can only lower a score): unconverged
indicators ×0.8, gaps ×0.8, partial history ×0.9, each stale other timeframe ×0.9, each other
timeframe without a usable trend ×0.9; other primary-timeframe warnings have an explicit policy
(`WARNING_PENALTIES` in `ranking.py`: e.g. invalid/misaligned candles ×0.9, candles in the
future ×0.8, duplicates ×0.95; removed open candle, undefined RSI/VWAP ×1.0) and **unknown**
warning codes get ×0.9 (`UNRECOGNISED_WARNING:<code>`), so a new warning can never leave a score
unchanged by accident. Every result returns each component's value, weight, points and
explanation, the factor and its reasons. Weights: `AFA_SCANNER_WEIGHTS` (JSON, partial overrides
merge with the defaults). Only the proportions of the weights matter: they are normalised to
shares that sum to 1 (each weight is divided by the largest one before summing), so any finite
weights - even near the float maximum, 1e308 - score without overflow. Invalid weights (NaN,
infinite, negative, all zero, unknown component) are rejected when the settings are loaded,
with a clear message, never during a scan.

Guards: every component is clamped to 0..1; NaN, ±infinity or non-numeric inputs are treated as
missing (component 0, never 1) and add `INVALID_INPUT:<field>` ×0.8; a negative zone distance
counts as "at the zone"; weights must cover all components, be finite, ≥ 0 and not all zero
(`ValueError` otherwise); the final score is checked to be finite and within 0..100.

Why this is not a signal: the components only measure how pronounced past conditions are. A high
score says "this market currently shows strong, consistent, well-documented conditions worth a
closer look" - nothing about direction to take, timing or expected outcome. No backtest has
evaluated these scores (that is a later stage).

## Rate limits and resources

* Universe: 2 requests per refresh (cached for `AFA_SCANNER_UNIVERSE_TTL_SECONDS`, default 1 h).
* Fills: bounded by `AFA_SCANNER_MAX_FILL_SERIES`; every request goes through the shared,
  thread-safe client-side limiter (`AFA_OKX_RATE_LIMIT_REQUESTS_PER_2S`, default 8 / 2 s - below
  OKX's limits), with the existing retry/backoff and timeouts.
* Threads: each scan has its own pool of at most `AFA_SCANNER_MAX_CONCURRENCY` threads (default
  4) - a hard limit, also when instruments time out. No WebSocket subscriptions.
* Cancellation is cooperative (`app/market_data/cancellation.py`): the analysis thread checks
  its token between timeframes and stages, the HTTP layer checks it before every attempt, after
  every response (a late response is dropped, not stored) and during retry back-off sleeps.
  Python cannot kill a thread or abort an httpx request already on the wire: such a request ends
  within `AFA_REQUEST_TIMEOUT_SECONDS`, and the worker does not start another instrument until
  that thread has really finished.
* Instrument timeout (`AFA_SCANNER_INSTRUMENT_TIMEOUT_SECONDS`): the instrument becomes `ERROR`,
  its thread is cancelled and its late result discarded. Scan timeout
  (`AFA_SCANNER_SCAN_TIMEOUT_SECONDS`), cancel and a lost lock stop the whole scan; the run is
  stored with `stop_reason` (`cancelled_by_user`, `scan_timeout`, `advisory_lock_lost`,
  `task_cancelled`) and partial results (`scan_stopped_before_analysis(...)`,
  `analysis_interrupted(...)`).
* One scan per exchange at a time (advisory lock across processes on PostgreSQL). The lock and the
  in-process busy flag are released only after every thread of the scan has ended, so a new scan
  never overlaps an old one. A running scan checks its lock every `AFA_SCANNER_LOCK_CHECK_SECONDS`
  (5 s); if the lock connection is lost the scan stops immediately, makes no further REST fills
  and is stored as failed. Each check is bounded (`AFA_SCANNER_LOCK_CHECK_TIMEOUT_SECONDS`, 5 s,
  measured on the client; no server or TCP settings are changed): a check that does not answer
  in time counts as a lost lock, and its connection is abandoned - closed in the background once
  the probe returns, never reused. The next scan opens a fresh connection; if the old session is
  in fact still alive and holding the lock, PostgreSQL refuses the new lock (409) until it ends. Honest limit: between the loss and its detection (at most one check
  interval) another process may already have started a scan; the check shortens that window, it
  cannot close it.
* Manual runs have a cooldown (`AFA_SCANNER_MIN_RUN_INTERVAL_SECONDS`, 60 s). Universe fetches
  triggered through the API (`?refresh=true`, or a missing/expired cache) have their own
  (`AFA_SCANNER_UNIVERSE_REFRESH_COOLDOWN_SECONDS`, 300 s) counted from the last exchange
  **attempt, successful or failed**, so a failing exchange is not hammered either. Inside the
  cooldown a forced refresh is 429; an expired snapshot is served as is (see `fetched_at`); with
  no snapshot at all the answer is 429. Calls are serialised, so parallel requests cannot bypass
  it, and a failed attempt never discards the previous valid snapshot. Only the latest `AFA_SCANNER_KEEP_RUNS` scan runs are kept (scan
  records only - market data is never deleted). Rows left in `running` by a crashed process are
  marked `failed` (`interrupted: ...`) when the next scan of that exchange takes the lock.
* A scan task cancelled before it even started releases its guards through a task callback
  (run stored as `failed`, "cancelled before the scan started"); once started, its own cleanup
  does it - exactly one of the two paths runs. `ScannerService.wait()` never cancels the scan
  (the task is shielded); the application's periodic loop uses `wait(stop_on_cancel=True)`, which
  on shutdown stops the scan cooperatively and returns only after its threads have ended and its
  guards are released.

Measured live (OKX, 3 timeframes): 10 instruments with fresh data - 2 requests, 1.2 s; 50
instruments with 120 series filled - 242 requests in 61 s (~4 requests/s), 0 rate-limit responses,
0 errors. Synthetic: 60 instruments × 250 stored candles - 2.2 s.

## API

> **Security: there is no authentication in this API yet.** `POST /scanner/run`,
> `POST /scanner/cancel` and `GET /scanner/universe?refresh=true` trigger read-only exchange
> requests (bounded as above). Run the API **only on localhost** (docker-compose publishes it on
> `127.0.0.1:8000`) or behind a reverse proxy that authenticates callers. Never expose it
> directly to the internet.

| Endpoint | Purpose |
|---|---|
| `GET /scanner/universe[?refresh=true]` | eligible instruments with approximate liquidity, excluded instruments with reasons; a forced refresh during its cooldown is 429 with `Retry-After` |
| `GET /scanner/status` | idle/running/cancelling, progress, latest run |
| `GET /scanner/results[?status=CANDIDATE|PRELIMINARY|EXCLUDED|ERROR|NOT_SELECTED|ALL&condition=STRONG_TREND&limit=50]` | latest finished scan: summary + main ranking (default) or the preliminary ranking |
| `GET /scanner/results/{exchange}/{symbol}` | one instrument from the latest finished scan |
| `POST /scanner/run` | start a scan (202); 409 while one runs, 429 during a cooldown (`scan_cooldown`, `universe_refresh_cooldown`), 422 invalid parameters or limits exceeded |
| `POST /scanner/cancel` | cancel the running scan (202) or 409 |

```bash
curl -X POST http://127.0.0.1:8000/scanner/run -H 'content-type: application/json' \
     -d '{"timeframes": ["1h", "4h", "1d"], "max_symbols": 50, "allowed_conditions": ["STRONG_TREND"]}'
curl http://127.0.0.1:8000/scanner/status
curl 'http://127.0.0.1:8000/scanner/results?limit=10'
curl http://127.0.0.1:8000/scanner/results/okx/BTC-USDT-SWAP
```

`POST /scanner/run` body (all optional): `timeframes`, `primary_timeframe`, `max_symbols`,
`min_candles`, `max_staleness_bars`, `min_quote_volume_24h`, `min_atr_percent`,
`max_atr_percent`, `allowed_conditions`, `include_symbols`, `exclude_symbols`, `fill_missing`,
`max_fill_series`, `refresh_universe`. Unknown fields are rejected. Validation (422): the same
rules as the settings; `include_symbols` / `exclude_symbols` at most 500 entries in the
exchange's perpetual format (`BTC-USDT-SWAP` on OKX); `max_staleness_bars` in (0, 50]; numbers
finite. A request can only **lower** the configured cost limits - `max_symbols` and
`max_fill_series` up to the configured values, no more timeframes than configured, and
`fill_missing` cannot be switched on when the configuration disables it.

CLI: `python -m app.scanner universe [--refresh]`, `python -m app.scanner run [--max-symbols N]
[--timeframes 1h,4h,1d] [--symbols A,B] [--no-fill] [--max-fill-series N]`,
`python -m app.scanner results [--limit N]`.

## Configuration (`AFA_SCANNER_*`)

| Variable | Default | Meaning |
|---|---|---|
| `ENABLED` | false | periodic scans inside the API process |
| `EXCHANGE` | okx | `okx` or `binance_usdm` |
| `INTERVAL_SECONDS` | 900 | periodic interval (60..86400) |
| `MIN_RUN_INTERVAL_SECONDS` | 60 | cooldown between manual runs |
| `MAX_CONCURRENCY` | 4 | worker tasks (1..16) |
| `MAX_SYMBOLS` | 50 | instruments per scan (1..500), most liquid first |
| `TIMEFRAMES` / `PRIMARY_TIMEFRAME` | 1h,4h,1d / 1h | analysed timeframes / ranking timeframe |
| `CANDLES` | 1000 | analysis window per timeframe |
| `MIN_CANDLES` | 200 | minimum primary-timeframe history |
| `MAX_STALENESS_BARS` | 2 | primary timeframe freshness limit (0 < x ≤ 50) |
| `MIN_QUOTE_VOLUME_24H` | 0 (off) | approximate USDT turnover filter |
| `MIN_ATR_PERCENT` / `MAX_ATR_PERCENT` | unset | volatility filter |
| `ALLOWED_CONDITIONS` | empty (all) | keep only instruments with one of these |
| `INCLUDE_SYMBOLS` / `EXCLUDE_SYMBOLS` | empty | explicit lists (≤ 500, exchange symbol format) |
| `UNIVERSE_TTL_SECONDS` | 3600 | instrument list refresh |
| `UNIVERSE_REFRESH_COOLDOWN_SECONDS` | 300 | minimum time between API-triggered exchange attempts, successful or not (0..86400) |
| `FILL_MISSING` / `MAX_FILL_SERIES` / `FILL_CANDLES` | true / 60 / 300 | REST fill policy |
| `FILL_MAX_CONSECUTIVE_FAILURES` | 3 | circuit breaker: failed fills in a row before filling stops (1..100) |
| `INSTRUMENT_TIMEOUT_SECONDS` / `SCAN_TIMEOUT_SECONDS` | 120 / 1800 | timeouts |
| `LOCK_CHECK_SECONDS` | 5 | advisory-lock check interval while scanning (0.1..300) |
| `LOCK_CHECK_TIMEOUT_SECONDS` | 5 | a lock check without an answer within this counts as lost (0.1..60) |
| `KEEP_RUNS` | 50 | stored scan runs |
| `WEIGHTS` | see ranking | JSON, partial overrides allowed; finite, >= 0, not all zero; only proportions matter |

No filter silently removes instruments: every exclusion is listed with its reason, and the
liquidity/volatility/condition filters are off by default.

## Known limitations

* Scores are heuristic and unvalidated; thresholds are conventional, not optimized.
* Liquidity is an approximation from one exchange's 24h tickers; Binance liquidity is unavailable.
* `max_symbols` keeps the most liquid instruments - less liquid ones are not analysed (`NOT_SELECTED`).
* A thread blocked inside one HTTP request (or a slow database call) cannot be interrupted; it
  ends within the request timeout. Until then its worker slot stays occupied and the scan (and its
  lock) waits for it - by design, so that no thread outlives its scan.
* Lost-lock detection is periodic and each check bounded (see above), not instantaneous. A slow
  but healthy database answering later than the check timeout also counts as a lost lock (the
  scan stops; the next one waits until the old session is gone).
* Several API workers (uvicorn `--workers N`): the advisory lock prevents parallel scans, but the
  manual-run cooldown, `POST /scanner/cancel` and the periodic loop are per process (cancel works
  only in the worker that runs the scan); progress of a scan in another worker is visible only
  through the stored run (`latest_run`). Run one API worker, or the CLI, for scans.
* The client-side rate limiter is per adapter instance / process; the stream process has its own.
  Several processes together can exceed the intended request rate.
* Freshly filled instruments have 300 candles (EMA 200 unstable) and are therefore PRELIMINARY
  unless `FILL_CANDLES` is raised or longer history is stored.
* A malformed ticker response makes liquidity unknown for the whole universe of that refresh.
* `/scanner/status` and `/scanner/results` load the stored run JSON (about 7.5 KiB per analysed
  instrument).
* No authentication (see API).
