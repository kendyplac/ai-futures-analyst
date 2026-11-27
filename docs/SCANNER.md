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
        |                cooldown for manual runs; run row in scanner_runs (status running)
        v
UniverseService.get (cached AFA_SCANNER_UNIVERSE_TTL_SECONDS)
   list_contracts (1 request) + fetch_tickers (1 batched request, OKX) -> eligible + excluded reasons
        v
selection: include/exclude lists, liquidity filter, max_symbols (most liquid first)
        v
bounded worker pool (AFA_SCANNER_MAX_CONCURRENCY tasks, each one instrument at a time in a thread)
   per timeframe: stored candles -> (only if missing/stale and budget left) REST fill via the
   existing rate-limited adapter -> build_series -> analyze_series (Stage 5) -> compare_timeframes
   -> derive_conditions -> eligibility -> score_instrument
        v
summary + ranked results -> scanner_runs (JSON); GET /scanner/* read them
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
   data. A regional block or IP ban stops all further fills for that scan (`rest_fill_blocked`).

Note: 300 filled candles are enough for every indicator except EMA 200 (needs 661); such
instruments get the `UNSTABLE_INDICATORS`/`PARTIAL_HISTORY` quality penalty. Set
`AFA_SCANNER_FILL_CANDLES=700` (about 3 requests per series) to avoid that.

## Eligibility for ranking

Read from the primary timeframe (`AFA_SCANNER_PRIMARY_TIMEFRAME`). Excluded (never ranked) when:
`no_data`, `analysis_error`, `insufficient_history(n < min)`, `stale_data(age bars > max)`,
`insufficient_data_for_trend` (unconverged EMA 50 etc.), `volatility_below_min` /
`volatility_above_max` / `volatility_unknown` (only when ATR filters are set),
`no_allowed_condition` (only when allowed conditions are set). Before analysis:
`not_in_include_list`, `in_exclude_list`, `below_min_quote_volume_24h`, `liquidity_unknown`
(only when the liquidity filter is on). `NOT_SELECTED` = eligible but beyond `max_symbols` -
not analysed, not ranked.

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
timeframe without a usable trend ×0.9. Every result returns each component's value, weight,
points and explanation, the factor and its reasons. Weights: `AFA_SCANNER_WEIGHTS` (JSON, partial
overrides merge with the defaults).

Why this is not a signal: the components only measure how pronounced past conditions are. A high
score says "this market currently shows strong, consistent, well-documented conditions worth a
closer look" - nothing about direction to take, timing or expected outcome. No backtest has
evaluated these scores (that is a later stage).

## Rate limits and resources

* Universe: 2 requests per refresh (cached for `AFA_SCANNER_UNIVERSE_TTL_SECONDS`, default 1 h).
* Fills: bounded by `AFA_SCANNER_MAX_FILL_SERIES`; every request goes through the shared,
  thread-safe client-side limiter (`AFA_OKX_RATE_LIMIT_REQUESTS_PER_2S`, default 8 / 2 s - below
  OKX's limits), with the existing retry/backoff and timeouts.
* `AFA_SCANNER_MAX_CONCURRENCY` worker tasks (default 4); no per-instrument tasks, no WebSocket
  subscriptions. Timeouts per instrument and per scan; cooperative cancellation.
* One scan per exchange at a time (advisory lock across processes on PostgreSQL); manual runs
  have a cooldown (`AFA_SCANNER_MIN_RUN_INTERVAL_SECONDS`, 60 s). Only the latest
  `AFA_SCANNER_KEEP_RUNS` scan runs are kept (scan records only - market data is never deleted).

Measured live (OKX, 3 timeframes): 10 instruments with fresh data - 2 requests, 1.2 s; 50
instruments with 120 series filled - 242 requests in 61 s (~4 requests/s), 0 rate-limit responses,
0 errors. Synthetic: 60 instruments × 250 stored candles - 2.2 s.

## API

There is **no authentication** in this API yet. `POST` endpoints trigger read-only exchange
requests (bounded as above); expose the API only on a trusted network.

| Endpoint | Purpose |
|---|---|
| `GET /scanner/universe[?refresh=true]` | eligible instruments with approximate liquidity, excluded instruments with reasons |
| `GET /scanner/status` | idle/running/cancelling, progress, latest run |
| `GET /scanner/results[?status=CANDIDATE|EXCLUDED|ERROR|NOT_SELECTED|ALL&condition=STRONG_TREND&limit=50]` | latest finished scan: summary + ranked results |
| `GET /scanner/results/{exchange}/{symbol}` | one instrument from the latest finished scan |
| `POST /scanner/run` | start a scan (202); 409 while one runs, 429 during the cooldown, 422 invalid parameters |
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
`max_fill_series`, `refresh_universe`. Unknown fields are rejected.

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
| `MAX_STALENESS_BARS` | 2 | primary timeframe freshness limit |
| `MIN_QUOTE_VOLUME_24H` | 0 (off) | approximate USDT turnover filter |
| `MIN_ATR_PERCENT` / `MAX_ATR_PERCENT` | unset | volatility filter |
| `ALLOWED_CONDITIONS` | empty (all) | keep only instruments with one of these |
| `INCLUDE_SYMBOLS` / `EXCLUDE_SYMBOLS` | empty | explicit lists |
| `UNIVERSE_TTL_SECONDS` | 3600 | instrument list refresh |
| `FILL_MISSING` / `MAX_FILL_SERIES` / `FILL_CANDLES` | true / 60 / 300 | REST fill policy |
| `INSTRUMENT_TIMEOUT_SECONDS` / `SCAN_TIMEOUT_SECONDS` | 120 / 1800 | timeouts |
| `KEEP_RUNS` | 50 | stored scan runs |
| `WEIGHTS` | see ranking | JSON, partial overrides allowed |

No filter silently removes instruments: every exclusion is listed with its reason, and the
liquidity/volatility/condition filters are off by default.

## Known limitations

* Scores are heuristic and unvalidated; thresholds are conventional, not optimized.
* Liquidity is an approximation from one exchange's 24h tickers; Binance liquidity is unavailable.
* `max_symbols` keeps the most liquid instruments - less liquid ones are not analysed (`NOT_SELECTED`).
* A worker thread that times out keeps running in the background until its REST call returns
  (its result is discarded); cancellation takes effect between instruments.
* Scans started from the API run inside the API process; with several workers the advisory lock
  prevents parallel scans, but progress of a scan in another worker is visible only through the
  stored run (`latest_run`).
* Freshly filled instruments have 300 candles (EMA 200 unstable) unless `FILL_CANDLES` is raised.
* No authentication (see API).
