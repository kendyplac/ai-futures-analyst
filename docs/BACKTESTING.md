# Backtesting & strategy validation (Stage 13)

A point-in-time historical replay of the PRODUCTION signal (Stages 11-12) and risk (Stage 12.5) engines on stored
data, a deterministic simulation of the hypothetical trades with explicitly assumed costs, portfolio accounting on one
hypothetical account, metrics with uncertainty, chronological training / validation / later (held-out) segments, a rule
analysis, and reproducible, verifiable stored runs.

**The purpose is to measure, not to find a profitable configuration:**

* historical performance does not guarantee future results;
* every result is a hypothetical simulation;
* costs are assumptions;
* win rates and scores describe the past sample and are not probabilities of future success.

Backtests never place orders; the project has no exchange trading API.

```bash
alembic upgrade head                                   # migration 0011: backtest_runs / _decisions / _trades
python -m app.market_data.sync --exchange okx --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --timeframes 5m,15m,1h,4h,1d \
    --lookback-days 30                                 # the stored history a backtest reads (no network during a run)
python -m app.derivatives oi-backfill --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --period 1H --days 30
python -m app.derivatives funding-history --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --days 40
python -m app.backtesting run --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --timeframes 1H \
    --start 2026-11-03T00:00:00Z --end 2026-12-01T12:00:00Z \
    --in-sample-end 2026-11-17T00:00:00Z --validation-end 2026-11-24T00:00:00Z --walk-forward-days 7 \
    --instrument BTC-USDT-SWAP=0.01,0.01,0.01,0.1 --instrument ETH-USDT-SWAP=0.1,0.01,0.01,0.01
python -m app.backtesting metrics 1 --scenario base --segment out_of_sample
python -m app.backtesting analysis 1                   # rule analysis, threshold sweep, walk-forward, cost sensitivity
python -m app.backtesting verify 1 --replay            # integrity + a full re-run compared by hash
curl 'http://127.0.0.1:8000/backtests/runs/1/metrics?segment=out_of_sample'
```

## Methodology

1. **Decisions** (`app/backtesting/replay.py`; since Stage 14, `evaluate` and `decision_record` are shared with the
   forward test, and the records are byte-identical).
   * **A known timing optimism (found in Stage 14):** a final derivatives bar is treated as available at its period
     end, but a live system stores it as final only 300 s later (docs/FORWARD_TESTING.md, Limitations). On 1H / 4H
     the replay therefore uses one more derivatives bar than a live decision at the same bar close could.
   * Decision times are the bar closes of each signal timeframe: from `start` (aligned up to the bar grid), every
     `step_bars` bars, while at least one bar remains before `end`.
   * At each decision time `t` the production readers build the snapshot (`signals.inputs.gather`), the production
     scorer decides (`signals.rules.score_for` with the timeframe's versioned rules), and the production risk engine
     assesses it (`risk.inputs.gather`, `risk.engine.assess`), with a transient signal that is never stored.
   * Nothing is re-implemented. The production `signals` and `risk_assessments` tables are never written; this is
     tested.
2. **Outcomes** (`simulator.py`, `portfolio.py`). Only after all decisions exist is the stored price and funding
   history of the period loaded, for outcomes. It can never feed a decision.
3. **Segments.**
   * Chronological, never shuffled:
     * in-sample: `[start, in_sample_end)`;
     * validation: `[in_sample_end, validation_end)`;
     * later period, stored as `out_of_sample`: `[validation_end, end)`. It is a held-out part of the SAME history,
       not an independent out-of-sample test: once the period has been examined (every stored period has been, see
       [STRATEGY_RESEARCH.md](STRATEGY_RESEARCH.md)) it is no longer independent evidence. Since Stage 14.1 every
       response that shows a segment carries `segment_label` and `independent_out_of_sample: false`; only forward
       data collected after a strategy freeze is out-of-sample.
   * A decision belongs to the segment of its decision time.
   * Each segment is simulated on its OWN account starting at the initial capital, and its positions are closed by the
     segment's end. No segment's trades, equity or positions reach into another; this is tested by comparing
     in-sample results with and without a later period.
   * Without a split the whole period is one in-sample segment, labelled as such: no held-out evidence.
4. **Walk-forward** (`--walk-forward-days N`): consecutive windows of N days, each simulated independently (base
   costs). Windows of the same rules over time show stability; they are not an optimisation.
5. **No tuning in this stage.** The rules are the production `signal-rules-1`, `signal-rules-intraday-1` and
   `risk-rules-1`, unchanged. Overrides (`--signal-overrides`, `--risk-overrides`) exist for controlled
   comparisons, and are stored with the run. Any future tuning must use the in-sample segment only, choose on the
   validation segment, and leave the later segment untouched until a final evaluation (once looked at, it is no
   longer held out).

## Point-in-time guarantees

| Input | Rule (enforced by the production readers) |
|---|---|
| candles | only candles CLOSED by `t` are read (open time <= `t` - one bar); a higher timeframe contributes its last closed candle. A candle opening exactly at `t` is not even counted (tested for signals and risk) |
| derivatives | the Stage 7.5 overview at `t`: values available by `t` (open interest and long/short bars once ended plus their delay, funding once settled) |
| news | items first seen by `t`, with a coverage check: collection must have been running |
| macro | event revisions seen by `t` |
| AI | `ai_mode=disabled` (default) replaces it with `disabled`; `point_in_time` uses only outputs created by `t` |
| risk | the same rules at `t`: the entry reference is the close of the last closed candle, the signal is 0 s old |

**What cannot be reconstructed, and how the backtest handles it:**

* **Macro calendar.** It is only known from the day collection started. For older `t` the coverage is unknown, so the
  production rules would block every signal with `macro_risk_unknown`.
  * `macro_mode=unavailable` (default) sets `require_macro_coverage=false` for the signal and risk rules. This is a
    parameter override, stored with the run.
  * Event risk that WAS known at `t` still applies.
  * Results therefore do not include macro event filtering for older periods, and say so.
  * `strict` keeps the production behaviour and shows the effect.
  * Today's calendar is never used for the past.
* **News.** It is only known from first sighting, so for older `t` the news component is missing: excluded and listed,
  never invented.
* **Derivatives.** History is limited to what was backfilled. OKX keeps about 1,440 bars of open interest per
  period (5m: 5 days, 15m: 15 days, 1H: 60 days) and about 90 days of 4H open interest and of settled funding. Without
  it, the 1H / 4H rules (which require derivatives) give NO TRADE (`required_component_missing`); it is reported,
  never substituted. Corrected in Stage 13.5: the Stage 13 runs had no 4H open interest because it had not been
  collected (`oi-backfill --period 4H`), not because OKX lacks it (see docs/STRATEGY_RESEARCH.md).
* **AI.** Stage 10 outputs exist only from when the analyst ran; disabled by default.

The lookahead test changes the data from a cut-off onward and checks that no decision at or before the cut-off
changes, and that later ones do.

## Execution model (defaults; configurable)

| Step | Rule |
|---|---|
| entry | market (taker) order at the OPEN of the bar after the decision. No such bar (missing data) = the signal expired. An open already beyond the stop or beyond the last target cancels the entry |
| levels | the risk assessment's stop and targets (unchanged; the stop is never moved) |
| each bar | first the OPEN: a gap through the stop fills the whole remainder at the open, never at the better stop price. Targets the open already passed fill at the target price, never better. Then the range |
| same bar touches stop and target | the order is unknown from OHLC. Complete 5m bars for that bar are walked if stored; otherwise the **stop is assumed first**, for the whole remainder (conservative). The counts of ambiguous bars, stops assumed first and bars resolved by 5m data are reported |
| targets | partial exits: 50 % at TP1, 25 % at TP2, 25 % at TP3 (`--exit-fractions`), limit orders filled on a touch at the target price (an assumption); quantities rounded down to the lot, the last leg takes the remainder |
| time exit | at the close of the bar `max_holding_bars` after the entry: 5m 48 (4 h), 15m 32 (8 h), 1H 48 (2 days), 4H 30 (5 days) |
| end of period | positions still open at a segment's end are closed at its last close: `end_of_period`, reported apart (unrealized when the period ended) |
| missing candles | never filled; flagged per trade (`data_gaps`); the next bar's open is checked for a gap through the stop |

## Costs (assumptions, never measurements)

Per-fill basis points of the fill price:

| Scenario | maker fee | taker fee | spread (full) | slippage | stop slippage | assumed funding / 8 h |
|---|---|---|---|---|---|---|
| optimistic | 2 | 5 | 1 | 1 | 2 | 0 |
| base | 2 | 5 | 2 | 3 | 5 | 0.0001 |
| stress | 5 | 10 | 5 | 10 | 20 | 0.0003 |

* **Market fills** (entry, stop, time and end exits) pay the taker fee, half the spread and the slippage (stops: the
  stop slippage).
* **Target fills** pay the maker fee only.
* **Funding** is paid or received at each funding time while open (longs pay positive funding, shorts negative), at
  the last close before it. It uses the stored settled history where that covers the trade; otherwise it assumes the
  scenario's rate on the 8-hour grid, always against the position. Such trades are flagged and counted.
* OKX's published regular-tier fees are 0.02 % maker and 0.05 % taker. Spread and slippage have no historical data
  here: the values are assumptions to vary, not a description of real execution.
* Every result is shown before costs (`pnl_before_costs`, `expectancy_r_before_costs`) and net, for every scenario,
  and the break-even cost per side is reported.

## Position sizing and the portfolio

* **Sizing** is the Stage 12.5 `size_position`, called with:
  * the account's realized equity at the decision time;
  * the configured risk %, at most the risk engine's maximum;
  * the configured leverage;
  * the open risk of the positions held (the aggregate budget);
  * the assessment's suitability (cautions);
  * the instrument specification.
* **Instrument specifications must be supplied**, e.g. from OKX's public instrument list: contract value, lot size,
  minimum size, tick size. Without one, a trade is refused (`no_contract_specification`), unless `--fractional-units`
  is given: an explicit hypothetical of base-asset quantities at 1e-8 with no lot constraints.
* **One shared account**, with these limits:
  * one position per symbol (`position_open_on_symbol`: no pyramiding, no netting);
  * at most `max_concurrent_positions` (3);
  * summed notional within `max_portfolio_exposure_percent` (300 %) of equity;
  * with a leverage, summed initial margin within the equity (`insufficient_margin`).
* **Cash accounting:**
  * cash moves when it happens: the entry fee at the entry, each exit leg net of its fee, funding at the final exit;
  * the equity curve has realized equity, plus mark-to-market at every decision (open positions at the last close);
  * drawdowns are on the mark-to-market curve, and also on the realized one.

## Metrics (`metrics.py`)

* **Counts:** trades, LONG / SHORT, wins / losses / break-even (net > 0 / < 0 / = 0) and their rates. Decision counts
  per segment: signals (LONG, SHORT, NO TRADE with every reason), risk decisions (APPROVED, REDUCED, REJECTED,
  NO_TRADE with every veto), trades taken and skips by reason.
* **Profit and loss:**
  * gross profit / gross loss: the net PnL of winning / losing trades. "Gross" here means before netting wins
    against losses; `pnl_before_costs` is the pre-cost figure;
  * net profit, return %, average trade / win / loss, largest win / loss;
  * expectancy per trade and in R (net PnL / planned risk at the entry reference), both before and after costs;
  * profit factor: undefined (`null`, with a note) when there is no losing trade.
* **Risk and costs:** maximum drawdown (money and %, mark-to-market and realized), average holding time, fees,
  spread, slippage, funding paid / received / assumed, break-even cost.
* **Exits and streaks:** exits by reason, ambiguous-bar counts, consecutive wins / losses, realized vs end-of-period
  PnL.
* **Breakdowns:** by side, timeframe, symbol, score range (0-39 ... 80-100), risk decision and trend regime (the
  signal timeframe's Stage 5 classification at the decision: descriptive).

Zero trades and zero gross loss give `null` rather than a division error.

## Statistical reliability

* **Win rate:** 95 % Wilson interval.
* **Expectancy in R:** 95 % percentile bootstrap interval (seeded, so reproducible). It assumes independent trades,
  which overlapping or serially correlated trades violate, so it is optimistic. If it includes 0, the result says so:
  no evidence of an edge.
* **No significance test is claimed.**
* **Sample warnings:** below 30 trades "far too few for any conclusion"; below 100 "a small sample".
* **Cost sensitivity:** every segment under every scenario, with the break-even cost.
* **Comparisons** (`compare`) warn when runs have different sample sizes or periods, and against choosing by the
  highest historical profit.

## Rule analysis (counterfactual)

Every decision whose levels could be computed is also simulated for ONE base unit, independently of any account (not a
portfolio), in R. This includes signals blocked as NO TRADE: the risk engine is run on a copy of their snapshot with
the raw direction (a copy, never a signal).

* **Grouping by rule:** outcomes are grouped by every rule that blocked or cautioned a decision (signal blocks and
  cautions, risk vetoes and cautions) and compared with the approved group. A blocking rule whose group has a lower
  mean R removed weaker setups in this sample.
* **Threshold sweep:** varies only the score threshold. It keeps decisions whose only signal block is the threshold
  (or none) and whose risk assessment has no veto.
* **Reading the results:** descriptive, not causal; one decision can carry several rules; small groups are flagged.
  Safety rules (macro, stale or missing data, integrity) are marked and never removed for profit.

## Persistence and reproducibility

* **Storage:** a run is stored (`backtest_runs`) as `running`. Its decisions (`backtest_decisions`), trades
  (`backtest_trades`) and results are written in ONE transaction that marks it `completed`. Failed and interrupted
  runs keep their configuration and error and store no partial results.
* **Immutability:** completed runs are immutable; the repository has no update path.
* **Each run stores:**
  * the full configuration and its hash;
  * the engine version (`backtest-engine-2`; version 1 before the Stage 13.5 decision-record fields) and the rule versions;
  * the exact signal and risk parameters used;
  * a data fingerprint: a SHA-256 of every candle in reach, and the counts of the derivatives, news, macro and AI
    rows known by the end;
  * every decision, trade, equity curve, drawdown series, metric and analysis;
  * a run hash over all of it.
* **`verify`** re-hashes the stored content, re-computes every metric from the stored trades and curves, and checks
  the configuration hash.
* **`verify --replay`** re-runs the backtest from the stored configuration. First it checks that the data fingerprint
  and the rules are unchanged; a backfill of the period is reported as "data changed", never as a mismatch. Then it
  compares the run hash.

## API (read-only) and CLI

| Route | CLI | Content |
|---|---|---|
| `GET /backtests/runs` | `list` | runs, newest first (`status`, `limit`, `offset`) |
| `GET /backtests/runs/{id}` | `show ID` | configuration, rule versions, parameters, fingerprint, summary, cost sensitivity, walk-forward, limitations |
| `GET /backtests/runs/{id}/metrics` | `metrics ID` | every metric of a `scenario` (default base) and `segment` (default the later segment, stored as `out_of_sample`, labelled NOT independent) |
| `GET /backtests/runs/{id}/trades` | `trades ID` | simulated trades with fills, costs and flags |
| `GET /backtests/runs/{id}/decisions` | `decisions ID` | replayed decisions, NO TRADE included |
| `GET /backtests/runs/{id}/equity` | `equity ID` | equity curve (realized and mark-to-market) and drawdown series |
| `GET /backtests/runs/{id}/analysis` | `analysis ID` | rule analysis, threshold sweep, walk-forward, cost sensitivity |
| `GET /backtests/runs/{id}/verify` | `verify ID [--replay]` | integrity (the API never re-runs) |
| `GET /backtests/compare?ids=1,2` | `compare 1 2` | key metrics side by side with sample-size warnings |
| `GET /backtests/config` | `config` | defaults, cost scenarios, execution model, limitations |

**Running a backtest:**

* Runs are started with the CLI only (`run`, with `--dry-run` to store nothing).
* Progress goes to stderr. Ctrl+C stops safely: the run is recorded as `interrupted` (exit 130).
* The read commands print exactly the API's JSON (tested).
* Errors are 404 `not_found`, 409 `not_completed`, 422 `invalid_parameter` and 503.

**Configuration:** every run option is a CLI flag, validated and stored with the run.

* Symbols, timeframes, start / end (at most 366 days, never in the future) and split boundaries.
* `--capital` (hypothetical), `--risk-percent` (at most `AFA_RISK_MAX_RISK_PERCENT`), `--leverage` (at most
  `AFA_RISK_MAX_LEVERAGE`), `--max-positions` and `--max-exposure`.
* `--instrument` / `--fractional-units`, `--exit-fractions`, `--max-holding` and `--step-bars`.
* `--costs` (scenario overrides), `--macro-mode` and `--ai-mode`.
* `--signal-overrides` / `--risk-overrides` (parameter names of the production rules), `--seed` and `--bootstrap`.

## How to read the results

* Read every segment under the base and stress scenarios, with its trade count and intervals. The later segment
  (`out_of_sample` in the stored data) is NOT independent evidence once the period has been examined.
* A positive training result that does not survive the later segment, or survives only the optimistic costs, is not
  evidence; a later segment that looks good is not evidence either (it is the same, already examined history).
* A run with fewer than 30 trades shows nothing.
* Compare runs only on the same period and symbols, and never pick a configuration by its historical profit.

## Real-data validation (2026-12-01, temporary SQLite, real OKX data)

**Data** (synced from OKX the same day):

* candles for BTC-USDT-SWAP and ETH-USDT-SWAP: 5m from 2026-11-21, 15m from 10-30, 1h from 09-22, 4h, 1d;
* open interest and long/short at the depth OKX serves per resolution: 1H open interest and long/short from 11-01,
  15m open interest from 11-16, 5m open interest and long/short from 11-26;
* settled funding from 10-22; the news sources and the Fed calendar (known only from 12-01).

**Contract specifications** came from OKX's public instrument list: BTC 0.01 BTC per contract, lot 0.01, tick 0.1;
ETH 0.1 ETH, lot 0.01, tick 0.01.

**Settings:** the defaults (hypothetical account of 10000 USDT, risk 0.5 %, at most 3 positions), `macro_mode` and
`ai_mode` at their defaults (macro coverage not required; AI disabled), production rules unchanged. Every run
verified; `verify --replay` of run 4 reproduced its run hash. All runs are reported, none is selected.

Net results in USDT. "Before costs" uses base-scenario sizes. R: expectancy in R with its 95 % bootstrap interval.

| Run | Segment (dates, UTC) | Decisions: LONG / SHORT / NO TRADE | Trades | Before costs | Net base | Net stress | R base [95 % CI] | Max DD base |
|---|---|---|---|---|---|---|---|---|
| 1H | in-sample 11-03 to 11-17 | 30 / 310 / 332 | 33 | +152.90 | +5.40 | -247.13 | +0.07 [-0.37, +0.49] | 2.69 % |
| 1H | validation 11-17 to 11-24 | 26 / 153 / 157 | 17 | -17.74 | -72.20 | -160.73 | -0.10 [-0.61, +0.48] | 2.92 % |
| 1H | later (stored `out_of_sample`, not independent) 11-24 to 12-01 12:00 | 39 / 148 / 173 | 14 | +78.98 | +30.20 | -48.11 | +0.00 [-0.44, +0.46] | 1.56 % |
| 15m | in-sample 11-17 to 11-24 | 0 / 386 / 958 | 41 | +349.85 | +73.69 | -374.08 | +0.06 [-0.30, +0.43] | 3.20 % |
| 15m | validation 11-24 to 11-27 | 6 / 108 / 462 | 12 | +168.82 | +84.40 | -51.10 | +0.16 [-0.36, +0.62] | 1.41 % |
| 15m | later (stored `out_of_sample`, not independent) 11-27 to 12-01 12:00 | 2 / 130 / 732 | 17 | +97.69 | -66.20 | -333.06 | -0.11 [-0.64, +0.38] | 2.33 % |
| 5m | in-sample 11-26 to 11-29 | 34 / 19 / 1675 | 12 | -1.36 | -135.09 | -353.15 | -0.30 [-0.89, +0.31] | 1.77 % |
| 5m | validation 11-29 to 11-30 | 0 / 65 / 511 | 8 | +14.20 | -69.71 | -209.71 | -0.27 [-0.94, +0.46] | 2.28 % |
| 5m | later (stored `out_of_sample`, not independent) 11-30 to 12-01 12:00 | 17 / 55 / 792 | 9 | -48.47 | -152.50 | -324.67 | -0.53 [-1.19, +0.16] | 1.85 % |
| 4H | 11-03 to 12-01 08:00 (all segments) | 0 / 0 / 340 | 0 | 0 | 0 | 0 | - | 0 |

How to read these runs:

* **Sample size.** Every segment has fewer than 50 trades. All are flagged "far too few for any conclusion", every
  bootstrap interval of expectancy in R includes 0, and no segment is evidence of an edge.
* **Costs.** Under base costs, 1H and 15m are about break-even (the break-even cost is roughly 5-16 bp per side), and
  stress costs make every segment negative. The 1H validation segment and the 5m later segment are negative
  even before costs.
* **5m** is negative before costs in two of three segments, and the cost floor blocked most 5m signals
  (`volatility_below_cost_floor`).
* **4H is NO TRADE throughout.** No 4H open interest had been collected, so the required derivatives component was
  missing (`required_component_missing`). Correction (Stage 13.5): this run's text originally blamed OKX; in fact
  OKX serves about 90 days of 4H open interest and the collection step had simply not requested it. With it
  collected, 4H runs trade (docs/STRATEGY_RESEARCH.md).
* **Few positions.** Most approved signals were skipped as `position_open_on_symbol`: one position per symbol with
  holding periods up to 2 days (1H).
* **Direction.** The 1H and 15m signals were overwhelmingly SHORT in this period: one market phase, not a balanced
  test.
* **Rule analysis (counterfactual, one unit, overlapping and descriptive).**
  * On 1H, higher score thresholds had a higher mean R: +0.07 at |score| >= 0 (996 outcomes) to +0.45 at >= 70
    (258).
  * On 15m and 5m the mean R stayed negative at every threshold.
  * This is one month of data, in-sample to the rules' design, and not a reason to change a threshold.
* **Same-bar ambiguity.** No ambiguous stop/target bar occurred in the portfolio trades of these runs.

## Limitations

* Costs are assumptions; no historical order-book, spread, slippage or fill data exists. Target fills on a touch are
  optimistic in thin markets.
* Same-bar ambiguity is resolved by 5m bars only where all of them are stored; otherwise stop-first is assumed (it
  may understate results; it never overstates them through fill ordering).
* There is no historical macro calendar or news coverage before collection started. Open interest history is short
  (OKX: about 1,440 bars per period, 90 days at 4H), which bounds every 1H / 4H backtest.
* Sizing uses realized equity. Funding is booked at a trade's final exit. Exchange margin tiers, liquidations and
  maintenance margin are not modelled.
* The bootstrap assumes independent trades; overlapping trades make it optimistic.
* The rule analysis is counterfactual and descriptive; groups overlap.
* A run reads up to 1000 candles per timeframe per decision (as production does): long 5m runs are slow
  (about 0.1-0.3 s per decision).
