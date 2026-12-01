# Signals & scoring (Stages 11-12)

An explainable, rule-based reading of one OKX USDT perpetual at one moment as **LONG**, **SHORT** or **NO TRADE**,
from the point-in-time results of every analysis stage. Every signal stores the exact inputs, parameters and rules
version it was computed with and can be re-computed and verified. **Analysis only:** nothing is traded, no order is
placed, no account or funds are touched, and the project contains no exchange trading API. The score is **not a
probability**, an expected return or a win rate - no statistical model stands behind it yet (Stage 13 backtesting
is where the rules get measured).

Timeframes: **1H** and **4H** (Stage 11, rules `signal-rules-1`) and **5m** and **15m** (Stage 12, rules
`signal-rules-intraday-1`, see [Short timeframes](#short-timeframes-5m--15m-stage-12-experimental)). **Short-timeframe
signals are experimental until validated by Stage 13 backtesting**, including fees, spread and slippage; they are not
validated against execution costs.

```bash
alembic upgrade head                                   # migration 0009 creates the signals table
python -m app.signals rules                            # rules version, weights, cautions, thresholds
python -m app.signals generate --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --timeframe 1H    # score now and store
python -m app.signals generate --symbols BTC-USDT-SWAP --as-of 2026-12-01T09:00:00Z --dry-run   # print only
python -m app.signals generate --symbols BTC-USDT-SWAP --timeframe 5m  # Stage 12, experimental (also 15m)
python -m app.signals rules --timeframe 5m             # the short-timeframe rules
python -m app.signals latest                           # newest signal per instrument and timeframe
python -m app.signals explain 1                        # why: factors, risks, NO TRADE reasons
python -m app.signals verify 1                         # re-compute from the stored inputs and compare
curl 'http://127.0.0.1:8000/signals/latest?timeframe=1H'
curl 'http://127.0.0.1:8000/signals/1/explanation'
curl 'http://127.0.0.1:8000/signals/latest?timeframe=15m'
curl 'http://127.0.0.1:8000/signals/rules?timeframe=5m'
```

## Scope (ROADMAP row 11)

"Explainable scoring -> LONG / SHORT / NO TRADE; every signal stores its inputs." One scoring engine combines the
existing stages through their own interfaces (no calculation is duplicated); NO TRADE is a full result, stored and
explained like any other; generation is a separate, deliberate operation (the CLI); the API only reads.

## Inputs: one `as_of`, every component isolated (`app/signals/inputs.py`)

| Component | Read through | Point-in-time rule |
|---|---|---|
| technical | Stage 5 `build_series` + `analyze_series` on the signal timeframe and the next higher one (1H -> 4h, 4H -> 1d) | only candles CLOSED by `as_of` are read (open time <= `as_of` - one bar); the Stage 5 `AnalysisEngine` always reads the latest candles, so it is not used - Stage 5 is unchanged |
| derivatives | Stage 7.5 `overview_view` with the signal timeframe | its own knowledge rules (values available by `as_of`, candles by market time once ended) |
| news | Stage 8 `items_view` for the currency over `AFA_SIGNAL_NEWS_HOURS` | items first seen by `as_of`; plus coverage: was a new item (any source) first seen within `AFA_SIGNAL_NEWS_COVERAGE_HOURS` before `as_of`? Without that evidence that collection ran, the absence of news means nothing |
| macro | Stage 9 `risk_view` | event revisions seen by `as_of` |
| ai | stored, validated Stage 10 outputs | created by `as_of`: classifications of the last 24 h on the currency (or market-wide), the latest commentary if its inputs are at most 6 h old |

A component that fails becomes `{"status": "error", ...}` in the snapshot; the others still count. Only the fields
the scorer uses (plus context) are kept; the snapshot is stored with the signal and hashed (SHA-256 of canonical
JSON).

## Scoring (`app/signals/scoring.py`, rules `signal-rules-1`)

A pure function `score(inputs, params)`: no I/O, no clock, no randomness.

**Directional components** (each -1..+1; weights sum to 1):

| Component | Weight | How |
|---|---|---|
| technical | 0.45 | trend 0.5 (BULLISH / BEARISH_TREND: votes / 3; SIDEWAYS - including a strong vote with ADX < 20 - counts 0), momentum 0.25 (MACD histogram sign; RSI above 55 +1, below 45 -1; converged values only), higher-timeframe trend 0.25 (+1 / -1 / 0, only if fresh); renormalised over the parts available. Missing, insufficient, stale (last candle older than 2 bars) or failing primary timeframe: the component is not available |
| derivatives | 0.35 | Stage 7.5 price vs open interest over the signal horizon (1H -> 4h, 4H -> 24h), read with its conventional association: price up + OI up +1, price down + OI up -1, price up + OI down +0.5 (short covering), price down + OI down -0.5 (long liquidation), a flat side 0. A non-OK status (STALE, NO_DATA, UNALIGNED ...) makes the component unavailable |
| news | 0.20 | Stage 8 items with a rule direction (bullish +, bearish -; mixed counts in the total only), each weighted by relevance x impact x confidence x freshness / 100^3; score = net direction x strength, strength = min(1, summed weight / `AFA_SIGNAL_NEWS_STRENGTH_FULL`). No directional item: 0 (if coverage is OK) |

`raw_score` = weight-normalised mean of the AVAILABLE components (a missing one is excluded, never counted as 0);
`coverage` = available weight / total weight; `agreement` = the share of directional strength (weight x |score|)
pointing the same way as `raw_score`; `quality` = round(100 x coverage x agreement).

**Cautions** (multiply the score by 1 - penalty; only against the signal's direction where it has one):

| Caution | Penalty | When |
|---|---|---|
| `funding_crowded` | 25 % | settled funding (8 h equivalent) >= +0.0005 for LONG, <= -0.0005 for SHORT (`AFA_SIGNAL_FUNDING_CROWDED_8H`) |
| `long_short_crowded` | 15 % | long share of accounts >= 0.80 for LONG, <= 0.20 for SHORT (`AFA_SIGNAL_LONG_SHARE_CROWDED`) |
| `rsi_overextended` | 15 % | RSI >= 70 for LONG, <= 30 for SHORT |
| `high_volatility` | 10 % | Stage 5 HIGH_VOLATILITY on the signal timeframe |
| `macro_elevated` | 10 % | Stage 9 crypto-volatility event risk `elevated` |
| `ai_high_importance_news` | 10 % | a validated AI classification of high importance on the currency or the market (last 24 h) |

`score` = round(100 x raw_score x product of (1 - penalties)), -100..+100.

**Blocks** - every one that applies is listed as a NO TRADE reason; LONG / SHORT only when none applies:

| Reason | Condition (default) |
|---|---|
| `required_component_missing` / `_stale` / `_error` | a required component (`AFA_SIGNAL_REQUIRED_COMPONENTS`: technical, derivatives) is not available |
| `coverage_below_minimum` | coverage < 0.75 |
| `macro_risk_unknown` | macro risk failed, or its calendar coverage is not OK while `AFA_SIGNAL_REQUIRE_MACRO_COVERAGE=true` (unknown event risk is not "no risk") |
| `event_risk` | crypto-volatility event risk at or above `high` (`AFA_SIGNAL_MACRO_BLOCK_LEVEL`), e.g. the FOMC pre-event window |
| `no_directional_input` / `no_direction` | nothing available / the available components cancel out |
| `score_below_threshold` | \|score\| < 40 after cautions |
| `factors_disagree` | agreement < 0.67 |
| `conflicting_factor` | an available component with \|score\| >= 0.5 points against the direction |
| `quality_below_minimum` | quality < 60 |

Thresholds are inclusive where they pass (\|score\| = 40, coverage = 0.75, agreement = 0.67, quality = 60 pass; a
component at exactly 0.5 against the direction blocks). Missing or stale data therefore lowers coverage and confidence
and, for required components or below the coverage minimum, leads to NO TRADE.

**AI is caution-only.** A validated Stage 10 output can only add the `ai_high_importance_news` caution - it can lower a
score or contribute to NO TRADE, never add direction, never change a weight, threshold or rule, never remove a block
(tested over many input variants). The model has no write path to the rules or settings.

## Explanation

Every signal carries `explanation`: a one-line summary (the decision, or every NO TRADE reason), `positive`,
`negative` and `neutral` components (with score and weight), `missing` components (with why), `risks` (cautions and
event-risk blocks) and `not_a_probability`. Next to it: every component with status, score, weight, contribution,
reason and evidence (trend votes, momentum inputs, the price/OI combination with its changes, news counts), the
cautions with penalty and basis, and the NO TRADE reasons with detail. `GET /signals/rules` publishes the current
weights, penalties and thresholds.

## Reproducibility and immutability

A signal row (`signals`, migration 0009, append-only) holds `as_of` (the input time), `created_at` (when it was
computed), `rules_version`, `decision`, `score`, `quality`, the input snapshot, the parameters (thresholds) and the
full result, plus the input hash. `verify` re-computes the result from the stored inputs and parameters with the rules
version the signal was made with and compares both the result and the input hash: a tampered row, or an unversioned
change of the rules, is detected. A rules version this build no longer implements is reported as not verifiable
(never silently re-scored). Changing rules means a new `RULES_VERSION`; stored signals keep theirs. Reads are
point-in-time: a signal exists for a query `as_of` only from its `created_at`.

## API

All `GET`, read-only, `/signals`; never generates. Errors use the derivatives envelope: 422 `invalid_parameter` /
`invalid_symbol` / `invalid_timeframe` / `invalid_as_of`, 404 `not_found`, 503 `database_not_configured` /
`database_error`.

| Route | Parameters (default) |
|---|---|
| `/signals/latest` | `symbols` (comma-separated, optional), `timeframe` (`5m` / `15m` / `1H` / `4H`; `1h` / `4h` accepted; optional), `as_of`: per instrument and timeframe the signal with the newest signal `as_of` known then |
| `/signals/history` | `symbol` (one), `timeframe`, `start` / `end` on the signal `as_of` (default the 7 days before `as_of`, at most 366 days), `decision` (LONG, SHORT, NO_TRADE), `limit` (100, 1..500), `offset`, `as_of` |
| `/signals/rules` | `timeframe` (optional): the rules a new signal of that timeframe would use - version, weights, parts, combinations, penalties, RSI levels, risk levels, thresholds; default the 1H / 4H rules; `5m` / `15m` the short-timeframe rules (with context weights). Always lists `verifiable_rules_versions` and `timeframe_rules` |
| `/signals/{signal_id}` | `as_of`: the signal with result, parameters, inputs and whether it is verifiable |
| `/signals/{signal_id}/explanation` | `as_of`: decision, scores, explanation, components, cautions, NO TRADE reasons, parameters |
| `/signals/{signal_id}/verify` | `as_of`: `{verified, input_hash_matches, result_matches, differences, reason}` |

List rows: `{id, exchange, symbol, timeframe, as_of, created_at, rules_version, decision, score, quality, coverage,
agreement, summary, no_trade_reasons}`.

## CLI

| Command | Does |
|---|---|
| `generate --symbols A,B [--timeframe 1H\|4H\|5m\|15m] [--as-of ISO] [--dry-run]` | reads the stored data (no network) at one `as_of` (default now, never in the future), scores and stores; `--dry-run` prints the signals with their inputs and stores nothing |
| `latest [--symbols] [--timeframe] [--as-of]` | `/signals/latest` JSON |
| `history --symbol S [--timeframe] [--start] [--end] [--decision] [--rows] [--offset] [--as-of]` | `/signals/history` JSON |
| `show ID [--as-of]` / `explain ID [--as-of]` / `verify ID [--as-of]` | `/signals/{signal_id}`, `/signals/{signal_id}/explanation`, `/signals/{signal_id}/verify` JSON |
| `rules [--timeframe]` | `/signals/rules` JSON (needs no database) |

The read commands print exactly the API's JSON (tested, and checked against the running API on live data). Exit codes:
0 ok (NO TRADE is a result, not an error); 1 a verification failed; 2 invalid arguments, an unknown signal or no
database.

## Configuration (`AFA_SIGNAL_*`)

| Variable | Default | Meaning |
|---|---|---|
| `MIN_ABS_SCORE` | 40 | 1..100 |
| `MIN_AGREEMENT` | 0.67 | > 0, <= 1 |
| `MIN_COVERAGE` | 0.75 | > 0, <= 1 |
| `MIN_QUALITY` | 60 | 0..100 |
| `CONFLICT_MIN` | 0.5 | > 0, <= 1 |
| `REQUIRED_COMPONENTS` | `technical,derivatives` | distinct of technical, derivatives, news, macro; must include technical |
| `REQUIRE_MACRO_COVERAGE` | true | unknown event risk blocks |
| `MACRO_BLOCK_LEVEL` | `high` | `elevated`, `high` or `critical` |
| `FUNDING_CROWDED_8H` | 0.0005 | > 0, <= 0.01 |
| `LONG_SHARE_CROWDED` | 0.80 | > 0.5, < 1 |
| `NEWS_STRENGTH_FULL` | 100 | 1..10000 |
| `NEWS_HOURS` | 24 | 1..168 |
| `NEWS_COVERAGE_HOURS` | 48 | 1..720 |
| `MAX_SYMBOLS_PER_RUN` | 50 | 1..200 |
| `MAX_QUERY_ITEMS` | 20000 | 100..200000 |
| `RETENTION_DAYS` | 0 | reserved; only 0 |

The parameters in force are stored with every signal; changing them affects new signals only.

## Short timeframes 5m / 15m (Stage 12, experimental)

**Status: experimental until validated by Stage 13 backtesting.** The rules below are editorial, like Stage 11's;
nothing has measured them against outcomes, and nothing has measured them against execution costs: every result says
`validated_against_execution_costs: false`. A 5m / 15m LONG or SHORT is an analytical reading, not an instruction,
and there is no claim of profitability. Analysis only: no order, no exchange trading API, no automated execution.

The 1H / 4H signals are unchanged: they keep `signal-rules-1`, the same input snapshot and the same result (tested
on the same data). The short timeframes have their own rules version, `signal-rules-intraday-1`
(`app/signals/scoring_intraday.py`), registered next to it in `app/signals/rules.py`. That registry decides which
rules score a timeframe and re-computes a stored signal with the version it was made with.

### Timeframe roles and multi-timeframe context

| Signal | Signal timeframe (entry timing) | Context timeframes (weight in `alignment`) | Broader trend (countertrend check) |
|---|---|---|---|
| 5m | 5m trend and momentum | 15m (0.3, intraday confirmation), 1h (0.4), 4h (0.3) | 1h, 4h |
| 15m | 15m trend and momentum | 1h (0.5), 4h (0.5) | 1h, 4h |

Each timeframe is analysed by the existing Stage 5 code (`build_series` + `analyze_series`, the same indicators and
trend classification; nothing is re-implemented) from its own candles closed by `as_of`. A higher timeframe
contributes its last CLOSED candle: at 10:30 the 4h context ends with the 04:00-08:00 bar, never the forming 08:00
bar. A context timeframe counts only if it is analysed, fresh (last close at most two bars before `as_of`) and
has a trend classification. Otherwise it is reported as missing with the reason (`NO_DATA`, `INSUFFICIENT_DATA`,
`ERROR`, `STALE`, ...) and the remaining weights are re-normalised. Every result carries `timeframe_alignment`:

* `timeframes`: per context timeframe, its direction (+1 / -1 / 0), classification or missing reason, weight and
  whether it agrees with the signal direction;
* `agreeing`, `conflicting`, `neutral`, `missing`: the lists;
* `countertrend`: true when 1h or 4h points against the signal;
* `confirmation_strength`: the share of the context weight that was available.

### Rules `signal-rules-intraday-1`

Directional components (normalised over the available ones, as in Stage 11):

| Component | Weight | Value |
|---|---|---|
| technical | 0.40 | the signal timeframe's trend (votes / 3; SIDEWAYS 0) and momentum (MACD histogram sign, RSI above 55 / below 45), 0.5 each, converged values only |
| alignment | 0.35 | the context trends as +1 / -1 / 0 with the context weights above |
| derivatives | 0.25 | the Stage 7.5 price vs open interest combination at the signal's bar size over 1 h: **UNSUPPORTED today** (see below), so unavailable - coverage 0.75 |

News is not directional on short timeframes (a 24 h window says nothing about 5-minute timing): it is a caution.

Cautions (multiplied; against the signal direction where it has one):

| Caution | Penalty | When |
|---|---|---|
| `countertrend` | 30 % | one of 1h / 4h points the other way |
| `high_volatility` | 20 % | Stage 5 `HIGH_VOLATILITY` on the signal timeframe: ATR % at or above the 80th percentile of the last 100 bars (noise) |
| `low_volume` | 15 % | Stage 5 `VOLUME_CONTRACTION`: the average volume of the last 5 bars at most 2/3 of the 20 bars before (thin, noisy moves) |
| `unconfirmed_breakout` | 15 % | a recent range breakout in the signal direction without above-average volume (relative volume < 1.5 or unknown): false-breakout risk |
| `funding_crowded` | 25 % | funding at or beyond `AFA_SIGNAL_FUNDING_CROWDED_8H` per 8 h on the signal's side (also a holding cost) |
| `long_short_crowded` | 15 % | long share of accounts at or beyond `AFA_SIGNAL_LONG_SHARE_CROWDED` on the signal's side |
| `rsi_overextended` | 15 % | RSI >= 70 for LONG, <= 30 for SHORT |
| `news_against_direction` | 15 % | the net news rule direction is at least `NEWS_AGAINST_MIN` (0.5) against the signal |
| `macro_elevated` | 10 % | elevated event risk (only reachable when the block level is raised above `elevated`) |
| `ai_high_importance_news` | 10 % | news classified high importance by the AI analyst (caution only, never directional) |

Blocks (NO TRADE; every one that applies is listed):

* a required component (`technical`, `alignment` by default) missing, stale or failing; coverage below 0.75;
* `countertrend_blocked`: **both** 1h and 4h point against the signal (`BLOCK_FULL_COUNTERTREND`, on by default;
  off, it becomes a `countertrend` caution);
* `event_risk` at or above `elevated` (a scheduled event dwarfs a 5-minute pattern) or `macro_risk_unknown`;
* `volatility_below_cost_floor`: the ATR of the signal timeframe as % of price is below `COST_ATR_MULTIPLE` (2) x
  the assumed round-trip fee (0.10 %), so a typical bar move cannot cover costs. `cost_check_unavailable` applies
  when there is no ATR. Equality passes;
* no direction; |score| below 50 after cautions; agreement below 0.70; quality below 65; a component at least 0.5
  against the direction.

All thresholds are inclusive (a value exactly at the limit passes).

### Execution costs: what is and is not known

`execution_costs` in every result:

* `assumed_round_trip_fee_percent`: an ASSUMPTION from `AFA_SIGNAL_INTRADAY_ROUND_TRIP_FEE_BPS` (10 bp = taker fees
  for entry and exit), not a measurement;
* `spread` and `slippage`: `not measured: the project has no order-book data`. Nothing is estimated or invented;
* `funding_rate_8h`: the stored funding rate when available;
* `atr_percent`, `cost_floor_percent`, `atr_covers_cost_floor`;
* `validated_against_execution_costs: false`.

### Inputs specific to 5m / 15m

The technical snapshot is `{status, primary, context}`; the 1H / 4H snapshot stays `{status, primary, higher}`. The
signal timeframe additionally records:

* `data_quality`: missing candles, gap count, candles excluded before the last gap. Gaps are reported, never filled:
  Stage 5 analyses only the candles after the last gap;
* `atr_percent`, `volume_state`, `relative_volume_last_candle`;
* `breakouts`: range breakouts from Stage 5 structure, with their volume confirmation.

Derivatives use the Stage 7.5 overview at the signal's bar size, as of `as_of`:

* **Price vs open interest**: Stage 7.5 verifies the candle alignment only for 1H, 4H and 1Dutc, so for 5m / 15m it
  reports `UNSUPPORTED` (`'5m' has no verified candle mapping`). It is recorded as such and never replaced by hourly
  data; the derivatives component is then unavailable, which lowers coverage to 0.75. Stage 7.5 is not modified.
* **Open interest**: the change over 1 h at the signal resolution (`open_interest`: status, change %, direction) is
  recorded as evidence only. It needs `oi-backfill --period 5m` / `--period 15m`.
* **Funding and long / short**: used for the crowding cautions. The 24 h long / short change needs history at that
  period; otherwise it is `NO_DATA` / `INSUFFICIENT_HISTORY` and the caution does not apply.

Data needed for a 5m / 15m signal, in addition to Stage 11's:

```bash
python -m app.market_data.sync --exchange okx --symbols BTC-USDT-SWAP --timeframes 5m,15m --lookback-days 4
python -m app.market_data.sync --exchange okx --symbols BTC-USDT-SWAP --timeframes 1h,4h --lookback-days 180
python -m app.derivatives oi-backfill --symbols BTC-USDT-SWAP --period 5m --days 1     # evidence only
```

1000 candles are read per timeframe (as in Stage 11), i.e. about 3.5 days of 5m and 10.4 days of 15m. Freshness is
two bars: a 5m signal needs a 5m candle closed within 10 minutes of `as_of`. Run the sync (or the Stage 4 stream)
right before generating.

### Configuration (`AFA_SIGNAL_INTRADAY_*`)

| Variable | Default | Meaning |
|---|---|---|
| `MIN_ABS_SCORE` | 50 | 1..100 (Stage 11: 40) |
| `MIN_AGREEMENT` | 0.70 | > 0, <= 1 |
| `MIN_COVERAGE` | 0.75 | > 0, <= 1 |
| `MIN_QUALITY` | 65 | 0..100 |
| `CONFLICT_MIN` | 0.5 | > 0, <= 1 |
| `REQUIRED_COMPONENTS` | `technical,alignment` | distinct of technical, alignment, derivatives, news, macro; must include technical |
| `REQUIRE_MACRO_COVERAGE` | true | unknown event risk blocks |
| `MACRO_BLOCK_LEVEL` | `elevated` | `elevated`, `high` or `critical` (Stage 11: `high`) |
| `BLOCK_FULL_COUNTERTREND` | true | both 1h and 4h against: NO TRADE |
| `ROUND_TRIP_FEE_BPS` | 10 | 0..200; an ASSUMPTION (entry + exit fees), not measured |
| `COST_ATR_MULTIPLE` | 2 | 0..50; ATR % must be at least this many round-trip fees |
| `NEWS_AGAINST_MIN` | 0.5 | > 0, <= 1 |

The crowding limits (`AFA_SIGNAL_FUNDING_CROWDED_8H`, `AFA_SIGNAL_LONG_SHARE_CROWDED`) and the news settings are
shared with Stage 11. The parameters in force are stored with every signal.

### Short-timeframe risks (why the rules are stricter)

5m and 15m moves are small relative to fees, spread and slippage; they are noisy and produce many false breakouts.
Low liquidity and funding times distort them, and scheduled events dominate them. The rules respond to each of these:

* a cost floor on ATR;
* noise, volume and breakout cautions;
* a stricter threshold, agreement and quality;
* an event-risk block from `elevated`;
* a block against the full broader trend.

None of this makes a short-timeframe signal reliable. Only Stage 13's measured replay with costs can say whether
any of it has value.

### Verification and immutability

Unchanged from Stage 11. A stored 5m / 15m signal keeps `signal-rules-intraday-1` and its parameters. `verify`
re-computes with exactly that version and those parameters. Stored parameters must match the version's parameter set
exactly: a missing or unknown key is reported as not verified, never filled with a default. A swapped rules version
or an altered snapshot is detected.

### Limitations (Stage 12)

* Experimental, unmeasured rules; no execution-cost validation; spread and slippage are unknown.
* Derivatives price vs open interest is unavailable below 1H until Stage 7.5 verifies a 5m / 15m candle mapping, so
  short-timeframe signals run at 0.75 coverage with technical and alignment only.
* Context timeframes are fixed (5m: 15m / 1h / 4h; 15m: 1h / 4h); the 1d trend is not used.
* Candles come from the stored data: generation does not fetch, so stale storage gives NO TRADE (by design).

**Live check (2026-12-01 11:00 UTC, temporary SQLite, real data).**

Collected live for BTC and ETH:

* OKX candles: 5m 4 days, 15m 12 days, 1h 45 days, 4h 180 days, 1d 400 days;
* 5m and 15m open-interest history (1 day), 5m long / short history and 3 days of funding;
* the six news sources and the Fed calendar.

`generate` at 11:00:55 UTC (all closed candles, no gaps, 4h context ending with the 04:00-08:00 bar):

* 5m BTC: **NO TRADE** at +67 (`volatility_below_cost_floor`: ATR 0.1948 % < 0.20 % floor; 15m up, 1h and 4h
  sideways);
* 5m ETH: NO TRADE at +31 (`countertrend` caution: 4h bearish, then `score_below_threshold`);
* 15m BTC: NO TRADE at +38 (`rsi_overextended`, `score_below_threshold`);
* 15m ETH: NO TRADE at +2 (technical +0.5 against alignment -0.5: `factors_disagree`, `conflicting_factor`,
  `quality_below_minimum`; `countertrend` and `low_volume` cautions);
* 1H: NO TRADE for both (+39, +35), with the Stage 11 rules.

Price vs open interest was `UNSUPPORTED` at 5m / 15m, as expected; the 1 h open-interest change was recorded (OK, up
about 0.55 %) and did not change any score. All six signals verified. The CLI read commands printed exactly the JSON
of the running API (12 of 12, including `rules --timeframe 5m / 15m`), and `timeframe=30m` / `1M` gave 422
`invalid_timeframe`.

## Safety

Stage 12.5 risk assessments ([docs/RISK.md](RISK.md)) reference stored signals by id and never modify them; a
signal's decision, score and verification are the same before and after it is assessed.

No order, position, account or funds API exists or is called; signals are rows in a table and JSON on a read-only
API. Generation reads the database only (no network). The AI analyst cannot change rules or bypass a block. Every
LONG / SHORT names its inputs, cautions and why no block applied; every NO TRADE names its reasons.

## Limitations

* The weights, mappings, penalties and thresholds are editorial rules (version `signal-rules-1`), not fitted or
  validated on outcomes; the conventional readings of price / open interest and crowding are conventions, not proven
  effects. Stage 13 must measure them before anyone relies on them.
* Supported timeframes: 1H and 4H with these rules (the derivatives overview needs the matching OKX open-interest
  history: a 4H signal needs 4H OI bars); 5m and 15m use the separate, experimental Stage 12 rules below.
* News directions come from the deterministic Stage 8 rules and are rare for majors; market-wide items carry no
  direction.
* News coverage is inferred from the newest first sighting (official sources publish irregularly; a long quiet period
  reads as "not covered").
* Candles are read by market time once closed: re-generating a signal for an old `as_of` after a candle backfill can
  differ from the stored one (which never changes).

**Live check (2026-12-01, temporary SQLite, real data).** OKX candles (BTC and ETH: 1h 45 days, 4h 170 days, 1d 420
days), 1H open interest, funding and long/short history (3 days), the six news sources and the Fed calendar were
collected live, then `generate --timeframe 1H` at 09:54 UTC: BTC-USDT-SWAP **LONG +46** (technical +0.25 - SIDEWAYS
trend on 1h with positive momentum and a bullish 4h trend; derivatives +1.0 - price and open interest both up over 4 h;
news 0 with coverage OK; macro coverage OK and no event risk; quality 100); ETH-USDT-SWAP **NO TRADE** at +35
(`score_below_threshold`). `generate --timeframe 4H`: NO TRADE for both (`required_component_missing`: no 4H open-interest
history was collected, so derivatives is unavailable; coverage 0.65). All four stored signals verified; `latest`,
`history`, `show`, `explain`, `verify` and `rules` printed exactly the JSON of the running API; `POST /signals/latest`
returned 405; `/derivatives/overview` kept its 10 keys.
