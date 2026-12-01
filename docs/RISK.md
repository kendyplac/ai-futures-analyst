# Risk management (Stage 12.5)

A deterministic, versioned risk assessment of one stored **LONG / SHORT** signal (Stages 11 and 12; timeframes 5m,
15m, 1H, 4H). The assessment proposes:

* a stop;
* mathematical targets;
* the reward/risk after the assumed fees;
* vetoes;
* a position size, only with explicitly supplied account inputs, within leverage and exposure caps.

**Analysis only:** nothing is traded, no order is placed, the project has no exchange trading API, and the risk
engine never creates a direction (it can only approve, reduce, reject or pass through a NO TRADE).

**Not guarantees:**

* the stop is not a guaranteed maximum loss: prices can gap through it, fills can be worse (slippage is not measured),
  and fees and funding add to the loss;
* targets are multiples of the stop distance, not predictions;
* every parameter is an editorial default, not optimised and **not backtested**. Stage 13 must measure them.

```bash
alembic upgrade head                                        # migration 0010: risk_assessments table
python -m app.risk rules --timeframe 5m                     # rules, parameters of one timeframe, formulas
python -m app.signals generate --symbols BTC-USDT-SWAP --timeframe 15m     # a signal first (Stages 11-12)
python -m app.risk assess 12                                # stop, targets, vetoes - no account, no size
python -m app.risk assess 12 --equity 10000 --risk-percent 0.5 --leverage 2 \
    --contract-value 0.01 --lot-size 0.01 --min-size 0.01 --tick-size 0.1 --dry-run   # with a size, store nothing
python -m app.risk for-signal 12                            # every assessment of signal 12
python -m app.risk explain 3                                # how the stop, targets and size were derived
python -m app.risk verify 3                                 # re-compute from the stored snapshot and compare
curl 'http://127.0.0.1:8000/risk/assessments/latest?timeframe=15m'
curl 'http://127.0.0.1:8000/risk/signals/12'
```

## Decisions

| Decision | Meaning |
|---|---|
| `APPROVED` | no veto, no caution; a size (when requested) within every cap |
| `REDUCED` | no veto, but the suitability is reduced by a caution and/or the size was capped by an exposure, leverage or aggregate-risk limit |
| `REJECTED` | at least one veto (all are listed, each with a machine-readable code and an explanation) |
| `NO_TRADE` | the signal itself is NO TRADE: there is no direction to assess, and none is created |

## Inputs: one `as_of`, isolated, nothing invented (`app/risk/inputs.py`)

The assessment time `as_of` (default now, never in the future) must be at or after the signal's creation: a signal
unknown at `as_of` cannot be assessed.

| Part | Read through | Point-in-time rule |
|---|---|---|
| signal | the stored row (never modified) and `signals.verify` | created by `as_of`; must still verify |
| market | Stage 5 `build_series` + `analyze_series` on the SIGNAL's timeframe | only candles CLOSED by `as_of` (a candle opening at `as_of` is not even read); the entry reference is the exact stored close of the last closed candle; ATR(14), ATR percentile and state, freshness (two bars), the consecutive candle count after the last gap, the last five confirmed swing highs / lows |
| funding | Stage 7.5 overview (through the Stage 11 reader) | values available by `as_of` |
| macro | Stage 9 event risk (through the Stage 11 reader) | revisions seen by `as_of` |
| account | only what was supplied for this assessment | never defaulted, never fetched |
| instrument | only what was supplied (e.g. copied from OKX's public instrument list: `ctVal` x `ctMult`, `lotSz`, `minSz`, `tickSz`, `lever`) | never assumed |

A failing part is recorded as `{"status": "error", ...}`; the others still count. The snapshot is stored with the
assessment and hashed (SHA-256 of canonical JSON).

## Rules `risk-rules-1` (`app/risk/engine.py`, pure)

### Stop

1. **ATR stop.** Distance = `k x ATR(14)` with a timeframe-specific `k`.
2. **Structure stop**, where reliable:
   * take the most recent confirmed swing low (LONG) below the entry, or swing high (SHORT) above it, within the last
     `structure_max_age_bars` (50) bars;
   * the stop goes `structure_buffer_atr` (0.25) ATR beyond that swing;
   * it is reliable only if this distance is at most `structure_max_atr` (3) ATR. A farther swing is ignored and the
     reason recorded.
3. **The wider usable distance is used.** The stop must be beyond both the noise (ATR) and the structure; a wider stop
   gives a smaller size for the same risk.
4. **Rounding: away from the entry**, to the tick size when supplied (otherwise to 1e-8). LONG stops are rounded
   down, SHORT stops up.
5. **Checks:**
   * the stop must be on the loss side of the entry, at a positive price and distance (`stop_invalid`);
   * its distance as a percentage of the entry must lie within the timeframe's `[min, max]` (inclusive):
     `stop_distance_too_small` / `stop_distance_too_large`. A stop is never widened or tightened to fit.

No entry or no ATR means no stop (`entry_unavailable`, `atr_unavailable`): a stop is never invented. The explanation
lists both candidates, which one was used and why.

### Targets and reward/risk

* `target_i = entry +/- ratio_i x stop distance` (default ratios 1, 2, 3 = TP1 1R, TP2 2R, TP3 3R), rounded TOWARD
  the entry (conservative). Each target reports its price, distance, reward/risk (gross, after rounding) and
  reward/risk after fees.
* `reward/risk after fees = (target distance - fee per unit) / (stop distance + fee per unit)`, where
  `fee per unit = entry x round_trip_fee_bps / 10000` (an ASSUMED 10 bp for entry + exit).
* `insufficient_reward_risk`: the best target's reward/risk after fees is below the timeframe's minimum (1.5). With a
  tight stop, the fees take a large share of a 1R move: this is where costs bite on short timeframes.

### Position sizing (linear USDT perpetuals only)

Only when account equity AND risk % are supplied. Otherwise the size is `unavailable`, the missing inputs are named,
and the decision is unaffected, unless `AFA_RISK_REQUIRE_SIZING=true`, in which case it is `REJECTED`.

```
risk %            = requested risk % x suitability (cautions), capped by the aggregate budget when open risk is given
risk amount       = equity x risk % / 100
loss per unit     = stop distance + fee per unit            (1 unit = 1 base coin; PnL per coin = price change in USDT)
quantity          = risk amount / loss per unit
allowed notional  = equity x min(max exposure %, 100 x leverage cap) / 100
leverage cap      = min(engine max leverage, requested leverage, instrument max leverage)   (those given)
quantity          = min(quantity, allowed notional / entry)                                  (exposure_capped)
contracts         = floor(quantity / contract value, to the lot size); quantity = contracts x contract value
                    (no contract specification: quantity rounded DOWN to 1e-8 base units)
margin estimate   = notional / requested leverage                  (only when a leverage is supplied)
```

Every rounding goes down for the quantity and up for the notional, margin and actual risk shown. The risk budget and
the caps are therefore never exceeded by rounding; a property test checks 300 random cases.

**Leverage does not make the risk smaller.** The loss at the stop is `quantity x loss per unit`, whatever the leverage.
Leverage only changes the margin posted, and it caps the notional (the margin cannot exceed the equity). Slippage is
not included: the realised loss can be larger.

Sizing blocks (the assessment is then `REJECTED` with `position_size_unavailable` and the reason):

* `risk_percent_above_maximum`: the requested risk % is above `AFA_RISK_MAX_RISK_PERCENT`. It is rejected, not
  silently lowered;
* `leverage_above_maximum`: above the engine or instrument maximum;
* `invalid_account_input`, `invalid_instrument_input`;
* `incomplete_contract_specification`: a lot or minimum size without the contract value;
* `aggregate_risk_exhausted`: the open risk already uses the aggregate budget;
* `below_minimum_size`: the budget buys fewer contracts than the minimum;
* `position_rounds_to_zero`.

Reductions (the assessment is then `REDUCED`; requested vs allowed exposure and the reason are shown):

* `suitability_reduced`: cautions;
* `aggregate_risk_capped`;
* `exposure_capped`: by the exposure or leverage cap.

The aggregate risk is checked only when the open risk is supplied; it is never assumed to be zero.

### Vetoes (all listed; fail closed where safety-critical information is missing)

| Code | When |
|---|---|
| `signal_no_trade` | the signal is NO TRADE (decision `NO_TRADE`) |
| `signal_integrity_failed` / `signal_unverifiable` | the stored signal does not verify / its rules version cannot be re-computed |
| `signal_quality_below_minimum` / `signal_coverage_insufficient` | below 60 / 0.75 |
| `signal_stale` | the assessment is more than `max_signal_age_bars` (1) bars after the signal's `as_of` (or before it) |
| `market_data_unavailable` / `market_data_stale` / `market_data_incomplete` | no analysis; last candle older than two bars; fewer than 100 consecutive candles after the last gap |
| `entry_unavailable` / `atr_unavailable` | no valid entry reference / ATR |
| `excessive_volatility` | ATR % above the timeframe's maximum |
| `stop_invalid` / `stop_distance_too_small` / `stop_distance_too_large` | see Stop |
| `take_profit_invalid` / `insufficient_reward_risk` | a target at a non-positive price / see Targets |
| `macro_event_risk` / `macro_risk_unknown` | crypto-volatility event risk at or above `high` / calendar coverage or the read failed |
| `funding_cost_excessive` | funding against the position >= 0.0015 per 8 h (longs pay positive funding, shorts negative) |
| `invalid_instrument_input` | a non-positive tick size |
| `position_size_unavailable` | sizing was requested (or required) and cannot be done safely |

Liquidity and spread are **not evaluated**: the project has no order-book data, so there is no such veto rather than
an invented one.

### Cautions (reduce suitability and the risk % used for sizing)

| Caution | Multiplier | When |
|---|---|---|
| `high_volatility` | 0.5 | Stage 5 `HIGH_VOLATILITY` (ATR percentile >= 80 over the last 100 bars) |
| `macro_elevated` | 0.5 | elevated event risk (below the block level) |
| `funding_against` | 0.75 | funding against the position >= 0.0005 per 8 h |

Multipliers combine (high volatility + elevated macro = 0.25).

### Timeframe-specific parameters (defaults, versioned with `risk-rules-1`; NOT optimised)

| | 5m | 15m | 1H | 4H | Why different |
|---|---|---|---|---|---|
| stop ATR multiple | 2.0 | 2.0 | 1.75 | 1.5 | short bars carry more wick noise relative to their ATR; a 4h ATR already spans many intraday swings |
| min stop % | 0.30 | 0.40 | 0.60 | 1.00 | a stop must be well outside the costs (0.10 % round trip) and the bar noise of its timeframe |
| max stop % | 1.5 | 2.5 | 4.0 | 8.0 | beyond this the stop no longer fits the timeframe's horizon |
| max ATR % | 1.0 | 1.5 | 3.0 | 6.0 | above: excessive volatility for the timeframe |
| target ratios | 1, 2, 3 | 1, 2, 3 | 1, 2, 3 | 1, 2, 3 | R multiples scale with the stop, which is already timeframe-specific |
| min reward/risk after fees | 1.5 | 1.5 | 1.5 | 1.5 | net of fees, so costs already weigh more on short timeframes |
| max signal age (bars) | 1 | 1 | 1 | 1 | in bars: 5 minutes for 5m, 4 hours for 4H |

## Hypothetical example (NOT real account data)

These numbers are made up for illustration, and they are the engine's exact output. Inputs:

* a 1H LONG signal; entry reference 60000 USDT, ATR(14) 600 (1 %);
* a hypothetical account of 10000 USDT, risk 1 %, leverage 3;
* contract value 0.01 BTC, lot size 0.01, tick size 0.1; the default fee assumption.

Stop, targets and reward/risk:

* stop: 1.75 x 600 = 1050 -> **58950.0** (1.75 % of the entry, within 0.60-4.0 %);
* targets: **TP1 61050.0** (1R), **TP2 62100.0** (2R), **TP3 63150.0** (3R);
* fee per unit: 60000 x 0.001 = 60;
* reward/risk after fees: 0.8919, 1.8378 and 2.7838 (the best, 2.78, is >= 1.5).

Position size:

* risk amount 10000 x 1 % = 100 USDT; loss per unit 1050 + 60 = 1110;
* 100 / 1110 = 0.09009009 BTC -> **9.00 contracts = 0.09 BTC** after rounding down to the lot;
* notional 5400 USDT, 54 % of equity, effective leverage 0.54; the caps allow 200 %;
* margin estimate 5400 / 3 = **1800 USDT**;
* actual risk 0.09 x 1110 = **99.90 USDT (0.999 %)**: never above the budget.

With a tighter stop the exposure cap binds. Hypothetical again: ATR 240, leverage 1.

* The stop is 59580.00, so 100 / 480 would be 0.2083 BTC = 125 % of equity.
* Leverage 1 allows 100 %, so the quantity is reduced to 0.16666666 BTC.
* The actual risk is 80 USDT (0.8 %) and the decision is `REDUCED` (`exposure_capped`).

## Persistence, verification and immutability

`risk_assessments` (migration 0010, append-only) holds:

* `signal_id`, a foreign key to `signals`, which is never altered;
* instrument and timeframe, `signal_decision`, `direction`;
* `as_of` (the assessment time), `signal_as_of`, `created_at`;
* `rules_version` and `decision`;
* `entry_reference`, `stop_loss`, `stop_distance`, `take_profits` (with reward/risk);
* `sizing_inputs` (exactly what was supplied), `sizing`, `quantity`, `notional`, `leverage`, `margin_estimate`;
* `block_reasons`;
* the input snapshot, its hash, the parameters and the full result.

`verify` re-computes the result from the stored inputs and parameters with the rules version the assessment was made
with. It compares the result, the input hash and the queryable columns: a tampered snapshot, result or column is
detected. Stored parameters must match the version's parameter set exactly; a missing or unknown key is reported as
not verified, never filled with a default. Changing rules means a new `RULES_VERSION`, and stored assessments keep
theirs. Reads are point-in-time: an assessment exists for a query `as_of` only from its `created_at`.

**Account data:**

* only the numbers you type are stored: equity, risk %, leverage, open risk %, and the instrument fields;
* nothing else exists to store: no account id, no keys, no connection;
* they are stored because verification needs them; `--dry-run` computes everything and stores nothing;
* the equity is never read from the configuration.

## API

All `GET`, read-only, under `/risk`. There is no order, position or trading endpoint. Errors use the shared envelope:

* 422 `invalid_parameter`, `invalid_symbol`, `invalid_timeframe` or `invalid_as_of`;
* 404 `not_found`;
* 503 `database_not_configured` or `database_error`.

The signal endpoints are unchanged.

| Route | Parameters |
|---|---|
| `/risk/assessments/latest` | `symbols`, `timeframe` (`5m` / `15m` / `1H` / `4H`; `1h` / `4h` accepted), `as_of`: per instrument and timeframe the newest assessment known then |
| `/risk/assessments/history` | `symbol`, `timeframe`, `start` / `end` on the assessment `as_of` (default 7 days, at most 366), `decision` (APPROVED, REDUCED, REJECTED, NO_TRADE), `limit` (1..500), `offset`, `as_of` |
| `/risk/signals/{signal_id}` | `as_of`: every assessment of one signal, newest first |
| `/risk/assessments/{id}` | `as_of`: the assessment with result, parameters, inputs and whether it is verifiable |
| `/risk/assessments/{id}/explanation` | `as_of`: the steps (entry, ATR and structure candidates, the stop used, each target, the size), vetoes, cautions, costs |
| `/risk/assessments/{id}/verify` | `as_of`: `{verified, input_hash_matches, result_matches, columns_match, differences, reason}` |
| `/risk/rules` | `timeframe` (optional): rules version, parameters (and one timeframe's picked out), caution multipliers, formulas, the configured account preferences |

## CLI

| Command | Does |
|---|---|
| `assess ID [ID ...] [--as-of] [--dry-run] [account] [instrument]` | assesses stored signals at one `as_of` and stores the assessments. It reads the database only (no network). Account flags: `--equity`, `--risk-percent`, `--leverage`, `--open-risk-percent`. Instrument flags: `--contract-value`, `--lot-size`, `--min-size`, `--tick-size`, `--instrument-max-leverage`. |
| `latest`, `history`, `for-signal ID`, `show ID`, `explain ID`, `verify ID` | the JSON of the matching route |
| `rules [--timeframe]` | `/risk/rules` (needs no database) |

The read commands print exactly the API's JSON (tested). Exit codes:

* 0 ok (REJECTED and NO_TRADE are results);
* 1 a verification failed;
* 2 invalid input, an unknown signal or assessment, or no database.

## Configuration

**General engine defaults** (`AFA_RISK_*`): editorial, not backtested. Per-timeframe values are JSON objects keyed
`5m` / `15m` / `1H` / `4H`; `1h` / `4h` are accepted, and a partial object overrides only the timeframes it names.

| Variable | Default | Validation |
|---|---|---|
| `STOP_ATR_MULTIPLE` | `{"5m":2.0,"15m":2.0,"1H":1.75,"4H":1.5}` | 0.5..10 |
| `MIN_STOP_PERCENT` / `MAX_STOP_PERCENT` | see the table above | 0 < min < max <= 50 |
| `MAX_ATR_PERCENT` | see the table above | > 0, <= 50 |
| `TAKE_PROFIT_RATIOS` | `[1, 2, 3]` per timeframe | 1..5 increasing ratios, each > 0 and <= 20 |
| `MIN_REWARD_RISK` | 1.5 per timeframe | 0..10 |
| `MAX_SIGNAL_AGE_BARS` | 1 per timeframe | 1..10 |
| `ROUND_TRIP_FEE_BPS` | 10 | 0..200; an ASSUMPTION |
| `MIN_SIGNAL_QUALITY` / `MIN_SIGNAL_COVERAGE` | 60 / 0.75 | 0..100 / > 0, <= 1 |
| `MACRO_BLOCK_LEVEL` / `REQUIRE_MACRO_COVERAGE` | `high` / true | elevated, high, critical |
| `FUNDING_CAUTION_8H` / `FUNDING_VETO_8H` | 0.0005 / 0.0015 | 0 < caution < veto <= 0.01 |
| `MIN_CANDLES` | 100 | 30..1000 |
| `REQUIRE_SIZING` | false | true: no approval without a size |
| `MAX_RISK_PERCENT` | 1.0 | > 0, <= 5: the most a supplied risk % may be (never a default risk %) |
| `MAX_LEVERAGE` | 3 | 1..20 |
| `MAX_EXPOSURE_PERCENT` | 200 | 1..2000 (notional as % of equity) |
| `MAX_AGGREGATE_RISK_PERCENT` | 3 | max risk %..20 |
| `STRUCTURE_MAX_AGE_BARS` / `STRUCTURE_BUFFER_ATR` / `STRUCTURE_MAX_ATR` | 50 / 0.25 / 3 | 5..500 / 0..2 / 0.5..10 |
| `MAX_SIGNALS_PER_RUN` / `MAX_QUERY_ITEMS` | 50 / 20000 | 1..200 / 100..200000 |

**User-supplied account parameters:**

* the CLI flags above, per assessment;
* optionally the preferences `AFA_RISK_ACCOUNT_RISK_PERCENT` (at most `MAX_RISK_PERCENT`) and
  `AFA_RISK_ACCOUNT_LEVERAGE` (at most `MAX_LEVERAGE`). Unset by default, they fill the risk % / leverage only when an
  `--equity` is given; the stored `sources` say where each value came from;
* the equity is never configured.

**Instrument-specific parameters:** the CLI flags, from the exchange's instrument list. Nothing is assumed, and only
linear USDT perpetuals (`*-USDT-SWAP`) are supported.

**Experimental parameters:** all of `risk-rules-1` (the ATR multiples, stop limits, targets, minimum reward/risk,
caution multipliers and caps) until Stage 13 measures them.

## Why backtesting is still required

None of these rules has been measured against outcomes. Questions such as these can only be answered by a
point-in-time replay of signals AND assessments with fees, spread and slippage assumptions, funding while holding, and
an out-of-sample split (Stage 13):

* is 1.75 ATR on 1h too tight?
* do 3R targets get hit?
* does the high-volatility caution help?
* how often do stops gap?

Until then, a risk assessment is a disciplined, explainable proposal, not evidence that a trade has an edge.

## Limitations

* No order-book data: spread, slippage and liquidity are not measured; no liquidity veto exists.
* Linear USDT perpetuals only; contract specifications must be supplied by hand (OKX's instrument list is not stored).
* Exchange margin tiers, maintenance margin, liquidation prices and fee tiers are not modelled; the margin is an
  initial-margin estimate.
* Aggregate risk is only as good as the supplied open risk %: there is no portfolio or position store (no trading).
* Swing levels and ATR come from stored candles; generation does not fetch, so stale storage gives a rejection.

**Live check (2026-12-01 12:03 UTC, temporary SQLite, real OKX data).** Real candles (5m, 15m, 1h, 4h, 1d), open
interest, funding, the news sources and the Fed calendar were synced. `generate` then produced six signals for BTC and
ETH on 5m / 15m / 1H.

* Five signals were NO TRADE; their assessments are `NO_TRADE` (`signal_no_trade`): no stop and no direction created.
* 1H BTC was **LONG +46**, assessed **APPROVED**:
  * entry reference 61193.9;
  * ATR stop 1.75 x 502.1 = 878.67 -> **stop 60315.23** (1.44 %);
  * the latest confirmed swing low (57831.3) was ignored: more than 3 ATR away;
  * targets 62072.57 / 62951.25 / 63829.92;
  * reward/risk after the assumed fees 0.87 / 1.80 / 2.74;
  * funding 0.0000665 per 8 h against the long: below the caution level;
  * size `unavailable` (no account supplied).
* A `--dry-run` with a HYPOTHETICAL account (10000 USDT, 0.5 %, leverage 2, contract 0.01 BTC, lot 0.01) sized it at
  5.31 contracts = 0.0531 BTC (notional 3249.40 USDT, 32.5 % of equity, margin estimate 1624.70) for an actual risk
  of 49.91 USDT (0.499 %). Nothing was stored.
* Every stored assessment verified.
* `latest`, `history`, `for-signal`, `show`, `explain`, `verify` and `rules` printed exactly the JSON of the running
  API (10 of 10).
* `timeframe=30m` gave 422, an unknown id 404, `POST` 405; `/signals/latest` was unchanged.
* The check found one defect, which was fixed: an assessment without account inputs stored a JSON `null` (counted by
  SQL `IS NOT NULL`). It now stores a real SQL NULL.
