# Analytical engine (Stage 5)

Read-only, descriptive analysis of candles that are already stored in the database.
It never calls an exchange, never writes to the database and produces **no trading signals,
recommendations or forecasts**. Every result carries this disclaimer.

## Architecture

```
GET /analysis/{exchange}/{symbol}?timeframes=...
          |
app/technical_analysis/api.py ── validates input, 503 without a database
          |
AnalysisEngine.analyze  (engine.py)         one pass per timeframe, errors isolated per timeframe
  ├─ CandleRepository.get_candles           last N closed candles (read only; provisional excluded)
  ├─ build_series        (series.py)        dedupe, drop invalid, gap count, warnings (no repair, no zero-fill)
  ├─ analyze_series      (engine.py)
  │    ├─ indicators.py  pure functions: EMA, RSI, MACD, ATR, ADX, Bollinger, volume SMA, RVOL, OBV, VWAP
  │    ├─ structure.py   pivots, swing structure, zones, consolidation, range events
  │    └─ classification: trend / volatility / volume states
  └─ compare_timeframes  (mtf.py)           agreement / conflict, short- vs long-term volatility
```

Inputs are converted from exact `Decimal` (database) to `float` for the calculations; all
outputs are finite floats or `null` - never `NaN`/`Infinity`.

## Indicators

`n` = number of candles. "First value" = index of the first defined output (needs index + 1
candles). Each indicator reports `status`, `required_candles` (first value), `converged_candles`
and `available_candles`:

* `INSUFFICIENT_DATA` - still in warm-up, value `null`;
* `UNSTABLE` - defined, but EMA-type smoothing still contains more than 1% of its start-up seed
  (`seed_weight`), so the value depends on where the analysed window starts (e.g. on real BTC
  1d data EMA 200 from 200 candles differed by -3.5% from the converged value). Unstable values
  are shown but **never used in classifications**;
* `UNDEFINED` - mathematically undefined (flat RSI, zero-width bands, zero volume);
* `OK` - converged.

Candles needed to converge (seed <= 1%): EMA 20: 67, EMA 50: 166, **EMA 200: 661**, RSI 14: 78,
ATR 14: 78, ADX 14: 91, MACD: 86; SMA-based indicators converge at their warm-up. The default
`candles=1000` therefore lets every indicator converge.

| Indicator | Formula | First value |
|---|---|---|
| EMA 20 / 50 / 200 | α = 2/(n+1); seed = SMA of the first n closes; EMA = α·close + (1-α)·EMA_prev | 19 / 49 / 199 |
| RSI 14 (Wilder) | changes Δ; avg gain/loss = mean of first 14, then (prev·13 + current)/14; RSI = 100 − 100/(1 + avgGain/avgLoss). avgLoss = 0 → 100; no change at all → `UNDEFINED` | 14 |
| MACD 12/26/9 | line = EMA12 − EMA26; signal = EMA9 of the line (SMA-seeded); histogram = line − signal | line 25, signal 33 |
| ATR 14 (Wilder) | TR = max(H−L, \|H−C_prev\|, \|L−C_prev\|) (undefined on the first bar); ATR = mean(TR₁..TR₁₄), then (prev·13 + TR)/14 | 14 |
| ADX 14 (Wilder) | +DM = up if up > down and up > 0 (up = H−H_prev, down = L_prev−L), −DM mirrored; Wilder sums S = S − S/14 + x (seed = sum of bars 1..14); DI = 100·S(DM)/S(TR); DX = 100·\|+DI − −DI\|/(+DI + −DI) (0 when both are 0, as TA-Lib); ADX = mean(DX₁₄..DX₂₇), then Wilder | DI 14, ADX 27 |
| Bollinger 20, 2 | middle = SMA20; ±2 · **population** stdev(20); bandwidth = (upper − lower)/middle; %b = (close − lower)/(upper − lower) (`null` when the bands have zero width) | 19 |
| Volume SMA 20 | SMA of volume (base asset units) | 19 |
| Relative volume 20 | volume_t / mean(volume_{t−20..t−1}) - the current candle is **not** in its own baseline; `null` when the baseline is 0 | 20 |
| OBV | +volume on up close, −volume on down close, unchanged otherwise; starts at 0 on the first analysed candle, so only its changes are meaningful | 0 |
| VWAP (session) | Σ(typical·volume)/Σvolume, typical = (H+L+C)/3, reset at 00:00 UTC. `PARTIAL_SESSION` when the analysed window starts mid-session; `NOT_APPLICABLE` on 1d candles | 0 |
| Realized volatility | sample stdev of the last 20 log returns, annualized × √(seconds per year / timeframe seconds) (crypto trades 24/7) | 20 |

Verification: every indicator is unit-tested against hand-derived values (e.g. EMA on a linear
series lags exactly (n−1)/2; MACD on a linear series is exactly 7; ADX of a perfect channel is
100) and was cross-checked on real OKX candles against **TA-Lib** (EMA, RSI, MACD, ATR, ADX, ±DI,
BBANDS, SMA, OBV, TRANGE: identical first indices and relative error <= 2e-10) and an independent
pandas implementation. Known convention differences: TA-Lib outputs the MACD line only from
candle 34 and seeds the fast EMA later (differences vanish after convergence); TA-Lib's OBV
starts at volume[0], ours at 0. Indicators are causal: a regression test proves the value at
candle k never changes when later candles are added (no look-ahead).

## States (descriptive only)

| Area | Rule | States |
|---|---|---|
| Trend | three votes in {−1, 0, +1}: EMA alignment (20 > 50 > 200), close vs EMA200 (EMA50 if <200 candles), swing structure. Score ≥ +2 → bullish, ≤ −2 → bearish, else sideways; ADX < 20 forces SIDEWAYS; no EMA50 → insufficient | `BULLISH_TREND`, `BEARISH_TREND`, `SIDEWAYS`, `INSUFFICIENT_DATA` |
| Trend strength | ADX < 20 weak/absent, 20–25 developing, 25–50 strong, ≥ 50 very strong; plus +DI/−DI and distance from EMA50/200 | |
| Volatility | percentile of ATR/close among the last ≤ 100 ATR values (≥ 30 needed): ≥ 80 high, ≤ 20 low | `HIGH_VOLATILITY`, `LOW_VOLATILITY`, (normal) |
| Volume | mean volume of the last 5 candles / mean of the 20 before: ≥ 1.5 expansion, ≤ 0.667 contraction | `VOLUME_EXPANSION`, `VOLUME_CONTRACTION`, (normal) |
| Consolidation | Bollinger bandwidth ≤ 20th percentile of its last 120 values AND ADX < 20 | `CONSOLIDATION` |

## Market structure algorithms

* **Swing points (pivots):** a candle is a swing high if its high is above the 3 highs before
  it and not below the 3 after it (mirror for lows). The last 3 candles can never be confirmed
  swings, so structure always lags by 3 bars; a confirmed swing never disappears later
  (no repainting - regression-tested).
* **Swing structure:** compares the last two swing highs and lows (tolerance 0.1 × ATR):
  HH+HL → `UPTREND`, LH+LL → `DOWNTREND`, LH+HL → `CONTRACTING`, HH+LL → `EXPANDING`,
  equal highs/lows → `RANGE`.
* **Support / resistance zones:** prices of the last 60 swing points are sorted and grouped;
  a point joins a zone while it is within 1 ATR of the zone's lowest price (2 × 0.5 ATR,
  no chaining). Zones below the last close are *support*, above are *resistance*, a zone
  containing the price is `zones_at_price`. Up to 3 per side, ranked by number of touches,
  then recency, listed nearest first. **These are areas where price reacted in the past;
  nothing guarantees a future reaction.**
* **Range events:** in the last 3 closed candles, a close above the highest high (or below the
  lowest low) of the 20 candles before it is reported as `CLOSE_ABOVE_RECENT_RANGE` /
  `CLOSE_BELOW_RECENT_RANGE`, with relative volume and `volume_above_average` (RVOL ≥ 1.5).
  This is an observation, not a breakout trade.

## Multi-timeframe logic

For the requested timeframes (shortest first) the engine reports each trend classification and:

* `ALIGNED_BULLISH` / `ALIGNED_BEARISH` / `ALIGNED_SIDEWAYS` - every usable timeframe agrees;
* `CONFLICTING` - bullish and bearish both present; `MIXED` - trend on some, sideways on others;
* `INSUFFICIENT_DATA` - fewer than two usable timeframes. Timeframes without a trend
  classification **or with STALE data** are excluded (`timeframes_excluded`, `excluded_reasons`),
  so an old state is never compared with a current one.
* Volatility: annualized realized volatility of the shortest vs the longest timeframe; ratio
  > 1.25 `SHORT_TERM_ELEVATED`, < 0.8 `SHORT_TERM_SUBDUED`, else `SIMILAR`.

Agreement between timeframes describes past data; it is not evidence of a future move.

## Data quality

Reported per timeframe in `data_quality` and as `warnings` (`code` + `message`):

| Code | Meaning |
|---|---|
| `NO_DATA` | nothing stored for this timeframe |
| `INSUFFICIENT_DATA` | fewer than 30 candles - no analysis is attempted |
| `PARTIAL_HISTORY` | fewer than 200 candles - EMA 200 and long-term context missing |
| `STALE_DATA` | the newest stored candle closed more than 2 bars ago (`freshness.status = STALE`); stale timeframes are excluded from the multi-timeframe comparison |
| `UNCLOSED_CANDLES_EXCLUDED` | candles stored as final whose `close_time` is after "now" (clock skew, wrongly flagged rows) are treated as provisional and excluded |
| `CANDLES_IN_FUTURE` | candles that even open after "now" - check the clock / data |
| `MISALIGNED_CANDLES` | open times off the timeframe grid (UTC) - excluded |
| `MISSING_CANDLES` | gaps in the loaded window; only the candles **after the most recent gap** are analysed (`data_quality.excluded_before_last_gap`), because indicators across a gap are distorted (a 48 h gap turned a flat market into ADX 59 before this rule). A short remaining segment yields `INSUFFICIENT_DATA` |
| `INDICATOR_NOT_CONVERGED`, `PARTIAL_HISTORY` | some indicators `UNSTABLE` (fewer than 661 candles for EMA 200) |
| `UNCLOSED_LAST_CANDLE` | only when `analyze_series` is called directly with an open last candle |
| `DUPLICATE_CANDLES`, `INVALID_CANDLES` | removed before calculation (never repaired) |
| `ZERO_VOLUME_CANDLES`, `VOLUME_BASELINE_ZERO`, `VWAP_UNDEFINED`, `RSI_UNDEFINED` | values that cannot be computed are `null` |
| `PROVISIONAL_CANDLE_INCLUDED` | only with `include_provisional=true`; those values will change |

`status` per timeframe: `OK` (all indicators defined), `PARTIAL` (some missing), `INSUFFICIENT_DATA`,
`NO_DATA`, `ERROR` (a calculation failed - reported, other timeframes still returned).
`calculation_status` overall: `OK`, `PARTIAL`, `INSUFFICIENT_DATA` or `ERROR`.

## API

```
GET /analysis/{exchange}/{symbol}
    exchange: binance_usdm | okx
    timeframes: comma-separated subset of 1m,5m,15m,1h,4h,1d   (default 1h,4h,1d)
    candles: 30..1500 most recent closed candles per timeframe (default 1000)
    include_provisional: false (default) | true
```

Examples:

```bash
curl 'http://127.0.0.1:8000/analysis/okx/BTC-USDT-SWAP?timeframes=15m,1h,4h,1d'
curl 'http://127.0.0.1:8000/analysis/okx/ETH-USDT-SWAP?timeframes=1h&candles=300'
```

Response (abridged):

```json
{
  "instrument": "BTC-USDT-SWAP", "exchange": "okx", "sources": ["okx_rest_v5"],
  "generated_at": "...", "timeframes_requested": ["1h", "4h"], "timeframes_analyzed": ["1h", "4h"],
  "candle_count_total": 1000, "calculation_status": "OK",
  "timeframes": {
    "1h": {
      "status": "OK", "candle_count": 500, "freshness": {"status": "FRESH", "age_seconds": 812.4, "max_age_seconds": 7200},
      "states": ["BEARISH_TREND"],
      "trend": {"classification": "BEARISH_TREND", "score": -2, "votes": {...}, "strength": {"adx": 31.8, "category": "STRONG", ...}},
      "indicators": {"ema_20": {"value": 60539.9, "status": "OK", "required_candles": 20, "available_candles": 500}, ...},
      "volatility": {...}, "volume": {...}, "structure": {...}, "data_quality": {...}, "warnings": []
    }
  },
  "multi_timeframe": {"agreement": "MIXED", "trend_by_timeframe": {...}, "volatility_comparison": {...}},
  "warnings": [], "disclaimer": "Descriptive analysis of historical market data only. ..."
}
```

Errors: `422` for invalid exchange/symbol/timeframes/candles, `503` without a database.
Unknown symbols return `200` with `NO_DATA` per timeframe.

## Limitations - what the engine cannot do

* It does not predict prices and cannot tell whether a trend, zone or breakout will continue.
* Thresholds (ADX 20, percentiles 20/80, volume ×1.5, pivot width 3, zone width 1 ATR) are
  conventional heuristics, not optimized or validated for profitability.
* Results depend on the analysed window (`candles`): OBV level, percentiles and zones change
  with it; EMA-type values are window-dependent until converged (flagged `UNSTABLE`).
* Gaps are not filled; analysis restarts after the most recent gap, which can leave too few
  candles (`INSUFFICIENT_DATA`) after an exchange outage.
* Swing structure lags by 3 candles; zones only reflect the last 60 swing points.
* Volume is exchange-reported base-asset volume of one venue, not the whole market.
* Calculations use floating point (relative error ~1e-12 against an independent implementation).
* Only data already in the database is analysed - stale data is flagged but not refreshed.

## Performance

Measured on real data (PostgreSQL, one process): about 0.17 s per instrument for all six
timeframes at 1000 candles (~0.09 s at 500), i.e. ~17 s for 100 instruments sequentially. The
SQL query uses the unique index (index scan backward, < 1 ms on the server); most time is
pure-Python indicator math, which is CPU-bound (the GIL means concurrent API requests do not run
in parallel). For frequent analysis of 100+ instruments, cache results per closed candle or run
analysis in a separate worker process - not implemented yet.
