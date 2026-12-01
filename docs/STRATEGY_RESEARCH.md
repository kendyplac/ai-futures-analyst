# Data collection & strategy research (Stages 13.5 and 13.6)

**Bottom line (2026-12-01, BTC-USDT-SWAP and ETH-USDT-SWAP, real OKX data): the current strategy has NOT
demonstrated a measurable edge.**

* On the timeframes with the largest samples (15m and 5m), the production rules LOSE about 0.23-0.24 R per trade after
  assumed base costs in the training period. The 95 % bootstrap intervals lie entirely below zero.
* Before costs these signals are close to zero: about +0.03 R per trade. Costs turn "nothing" into a steady loss.
* The 1H and 4H samples are too small to conclude anything, and their means are negative in training and validation.
* None of the 8 pre-registered filter experiments survived its training test on any timeframe. No candidate was
  frozen, so there is no out-of-sample claim to make.

This is research on stored history with assumed costs; nothing here trades or places orders. The work splits into:

* `app/research/`: coverage, 4H open-interest derivation, collection, experiments;
* the existing backtesting engine (`app/backtesting/`, Stage 13), which replays the production rules;
* migration 0012: tables `collection_runs` and `research_experiments`.

## How to use it

```bash
alembic upgrade head                                     # migrations 0011-0012

# 1. what is stored, how complete, what looks wrong (read-only)
python -m app.research coverage --summary
python -m app.research coverage --symbols BTC-USDT-SWAP  # full detail: gaps, outliers, sources, lags

# 2. plan a collection, see the work it needs (no network), run it, resume it if interrupted
python -m app.research collect --symbols BTC-USDT-SWAP,ETH-USDT-SWAP \
    --candles 5m=35,15m=100,1h=160,4h=420 --open-interest 4H=90,1H=60,15m=15,5m=5 \
    --funding-days 90 --long-short 1H=60,5m=5 --dry-run
AFA_DERIVATIVES_ENABLED=true python -m app.research collect ...same plan...   # Ctrl+C is safe
python -m app.research collect --resume 1                # only unfinished / failed items are fetched
python -m app.research collections                       # runs with status, done / failed / pending items

# 3. the 4H open-interest derivation check
python -m app.research oi-check --symbol BTC-USDT-SWAP --days 60

# 4. a backtest with chronological segments (Stage 13), then the research on it
python -m app.backtesting run --symbols BTC-USDT-SWAP,ETH-USDT-SWAP --timeframes 15m \
    --start 2026-09-04T00:00:00Z --end 2026-12-01T12:00:00Z \
    --in-sample-end 2026-10-15T00:00:00Z --validation-end 2026-11-17T00:00:00Z \
    --instrument BTC-USDT-SWAP=0.01,0.01,0.01,0.1 --instrument ETH-USDT-SWAP=0.1,0.01,0.01,0.01
python -m app.research protocol                          # the pre-registered experiments and decision rules
python -m app.research factors 7 --segment in_sample     # what is associated with better / worse outcomes
python -m app.research experiments 7                     # run every pre-registered experiment, store the verdicts
python -m app.research list --run-id 7                   # the stored experiments of run 7 and their verdicts
python -m app.research experiment 21                     # one experiment: configuration, hash, results, reasons
python -m app.research oos 21 15                         # ONLY for a frozen candidate, ONLY on a run after its freeze
curl 'http://127.0.0.1:8000/research/coverage'           # read-only API: /research/{coverage, oi-4h-check,
                                                         #   collections, experiments, factors/{run}, protocol}
```

## 1. Data coverage and quality

The table shows stored history after this stage's collection (UTC, OKX USDT perpetuals). Rows are per symbol, and the
figures are identical for BTC and ETH.

| Series | First | Last | Rows | Missing | Gap % |
|---|---|---|---|---|---|
| candles 5m | 2026-10-27 18:35 | 2026-12-01 18:35 | 10,081 | 0 | 0.0 |
| candles 15m | 2026-08-23 18:15 | 2026-12-01 18:15 | 9,601 | 0 | 0.0 |
| candles 1h | 2026-06-24 18:00 | 2026-12-01 17:00 | 3,840 | 0 | 0.0 |
| candles 4h | 2025-10-07 16:00 | 2026-12-01 12:00 | 2,520 | 0 | 0.0 |
| candles 1d | 2024-09-22 | 2026-11-30 | 800 | 0 | 0.0 |
| open interest 5m | 2026-11-26 15:20 | 2026-12-01 18:45 | 1,482 | 0 | 0.0 |
| open interest 15m | 2026-11-16 15:30 | 2026-12-01 18:45 | 1,454 | 0 | 0.0 |
| open interest 1H | 2026-10-02 20:00 | 2026-12-01 19:00 | 1,440 | 0 | 0.0 |
| open interest 4H | 2026-09-03 00:00 | 2026-12-01 20:00 | 540 | 0 | 0.0 |
| long/short (accounts) 1H | 2026-10-02 20:00 | 2026-12-01 19:00 | 1,440 | 0 | 0.0 |
| long/short (accounts) 5m | 2026-11-26 15:20 | 2026-12-01 18:45 | 1,482 | 0 | 0.0 |
| funding (settled, 8 h) | 2026-09-03 00:00 | 2026-12-01 16:00 | 270 | 0 | 0.0 |
| liquidations | - | - | 0 | - | - |

**Quality.**

* No duplicates are possible (a unique key per instant), every series is strictly increasing on its UTC grid, and no
  candle is provisional, off-grid, zero-volume or has inconsistent OHLC.
* Return and range outliers are flagged and kept as stored: for example BTC 15m has 45 return outliers (beyond 12 x
  the median absolute deviation) and 10 range outliers, and ETH 5m has 55 and 16.
* The largest outliers coincide across timeframes and symbols (e.g. +4.2 % at 2026-11-23 13:45-14:00 UTC on 5m, 15m
  and 1h). That points to real market moves, not exchange errors.

**What limits the history** (the exchange, not the collector; asking for more returns nothing older):

* OKX serves about 1,440 bars of open interest and long/short per period: 5 days at 5m, 15 days at 15m, 60 days
  at 1H.
* 4H open interest and settled funding go back about 90 days.
* Liquidations exist only while the stream runs; it was never run, so there is no liquidation history.
* Candles go back much further.
* Because the 1H / 4H rules REQUIRE price vs open interest, 1H can be backtested over about 60 days and 4H over about
  90 days. The 5m / 15m rules need candles only, so they can be backtested over months.

## 2. The 4H open-interest limitation: investigation and resolution

* **Symptom.** In the Stage 13 run every 4H decision was NO TRADE (`required_component_missing`). Stage 13's
  documentation blamed OKX ("no 4H open-interest history").
* **Root cause.** That explanation was wrong.
  * The adapter lists `4H` in `OI_HISTORY_PERIODS`.
  * The Stage 7.5 overview at timeframe 4H reads `okx_rubik_oi_4H`, aligned with 4h candles.
  * `oi-backfill --period 4H` returns data: 540 bars per symbol, about 90 days.
  * The 4H series had simply never been collected. `docs/BACKTESTING.md` is corrected.
* **Resolution.** The native 4H series is now collected and the production rules read it unchanged; the 4H backtest
  below trades. No signal dependency or contract was changed.

**Can 4H be derived from 1H?** (`app/research/oi_aggregation.py`, tested)

* **Method.** Open interest is a STOCK (contracts open at an instant), not a flow, so hourly values must not be
  summed. An OKX open-interest bar carries the value at the END of its period, so the 4H value at a 4H boundary `B` is
  the 1H observation whose period ends exactly at `B`.
* **Strict rules:**
  * nothing is interpolated, averaged or forward-filled;
  * a missing boundary observation stays missing, reported with how many of the window's four hourly observations
    exist;
  * a derived bar exists for `as_of` only if its source is final, available and ended by then;
  * an unfinished window is never derived.
* **Evidence (60 days).** Derived equals native at 341 of 360 boundaries for BTC and 346 of 360 for ETH. The others
  differ by at most 0.14 %, so OKX's 4H snapshot is not always the hourly snapshot at the same instant.
* **Verdict.** A close approximation, **not a substitute**. Since the native series exists, the derivation stays a
  validated cross-check (`python -m app.research oi-check`, `GET /research/oi-4h-check`) and is not wired into the
  signal rules.

## 3. Historical collection

`app/research/collect.py` adds planning, limits, progress and resume ON TOP OF the existing collectors (nothing is
re-implemented). Those collectors already page, rate-limit, retry with backoff, enforce request budgets and save
idempotently: a stored final row is never modified.

* **Plan.** Validated `dataset x symbol x series x days` items with hard caps per item:
  * candles: 5m 90 days, 15m 365, 1h 730, 4h 1500, 1d 3000;
  * open interest, funding and long/short: 366 days;
  * at most 40 items per run.
* **Dry run.** Estimates each window's missing rows and requests from what is stored, with no network. The run is
  refused when the estimate exceeds `--max-requests`.
* **Progress.** Stored per item after every item (`collection_runs`): status, start / finish times, rows inserted,
  error, source endpoint, and a gap report of the series afterwards. Ctrl+C marks the run `interrupted`; `--resume`
  fetches only unfinished or failed items. Completed runs are immutable.
* **Incremental.** Candles fetch only the head, interior gaps and tail of the window; derivatives upsert
  idempotently.

**Exercised on real data (2026-12-01):**

* **Run 1** had 22 items. The dry run estimated 32 requests. Candle heads were filled (+864 5m bars per symbol);
  15m / 5m open interest was topped up.
* **Two defects** were found and fixed:
  * a long/short collector returns ONE report, not a list, so all four long/short items failed and the run ended
    `partial`;
  * the dry run counted every long/short source at a period instead of the collected one.
* **Resume.** `--resume 1` fetched only the four failed items, and run 1 ended `completed`.
* **Run 2** was interrupted with SIGINT after 2 of 14 items (`interrupted`); `--resume 2` completed the other 12.
* **Gaps after collection.** The gap report after each item found no interior gap. The only rows reported missing
  were the first bar of the 90-day 4H and 60-day 1H open-interest windows, just beyond what OKX still serves.
* **Effect on stored backtests.** A collection that adds rows a stored run could have seen changes that run's data
  fingerprint. `verify` stays `True`: the stored content is intact. But `verify --replay` then reports "data changed"
  instead of re-running. Runs 5-8 were created before collection runs 1 and 2, and `verify 6 --replay` reports exactly
  that.
  To reproduce a run exactly, collect first and run the backtest afterwards.

## 4. Research method

**Backtests.** The production rules are replayed by the Stage 13 engine (now `backtest-engine-2`, whose decision
records also keep:

* volatility state, ATR %, the funding rate at the decision;
* the higher-timeframe trend and the component scores;
* the counterfactual trade's entry and exit times.)

All four use base / optimistic / stress cost scenarios (assumptions) and the real OKX contract specifications.

| Run | Timeframe | Training | Validation | Later period (NOT untouched) | Decisions |
|---|---|---|---|---|---|
| 6 | 4H | 09-05 to 10-15 | 10-15 to 11-03 | 11-03 to 12-01 12:00 | 1,050 |
| 5 | 1H | 10-04 to 10-20 | 10-20 to 11-03 | 11-03 to 12-01 12:00 | 2,808 |
| 7 | 15m | 09-04 to 10-15 | 10-15 to 11-17 | 11-17 to 12-01 12:00 | 16,992 |
| 8 | 5m | 11-03 to 11-17 | 11-17 to 11-26 | 11-26 to 12-01 12:00 | 16,416 |

**The "later period" is NOT an out-of-sample period.**

* Stage 13 already looked at November for every timeframe, so those weeks are not untouched. They are shown for the
  baseline (production rules, no selection involved) and never used for an experiment.
* No genuinely untouched historical period exists today: every stored day has been seen. The only honest
  out-of-sample test left is FORWARD, on data collected after a candidate's freeze time; `app.research oos` enforces
  that.

**Unit of evidence: non-overlapping trades in R.**

* Each approved decision has a counterfactual one-unit outcome in R per cost scenario.
* Consecutive decisions on one symbol are nearly the same trade, so a research trade is taken only when no earlier
  one on that symbol is still open: one position per symbol, as the portfolio does.
* R is independent of account size; it ignores compounding and capital shared across symbols. Portfolio results in
  money (Stage 13 simulation, hypothetical 10,000 USDT) are shown alongside.

**Protocol** (`research-filters-1`). It was fixed in code before any experiment was run on real data. It was NOT
fixed before every result was known: Stage 13's aggregate baseline was known when the filters were chosen.

The protocol:

1. Baseline: the production rules, unchanged.
2. Each experiment adds ONE filter with ONE parameter fixed a priori. There is no grid, no search, and no combination
   of filters.
3. Training passes only if:
   * baseline and filtered n >= 30;
   * the mean net R (base costs) improves by >= 0.10 R;
   * the mean net R under STRESS costs is > 0 (a filter must survive pessimistic costs).
4. Validation applies only to training survivors and passes only if:
   * filtered n >= 20;
   * the mean net R (base) is > 0 and above the validation baseline;
   * the stress mean R is >= 0.
5. A survivor is frozen (parameters, hash, time); its out-of-sample result comes only from decisions after the freeze.

**Multiple testing.** 8 filters x 4 timeframes = up to 32 tests; at a 5 % level one or two false "improvements" are
expected by chance. The separate validation period is the guard, not a significance test.

## 5. Baseline performance (production rules)

**Research trades in R**, non-overlapping. CI is the 95 % bootstrap interval of the base mean (assumes independent
trades, so it is optimistic).

| Run | Segment | n | Mean R before costs | Mean R base | Mean R stress | Win rate | Max DD (R) | CI (base) |
|---|---|---|---|---|---|---|---|---|
| 4H | training | 25 | +0.034 | -0.054 | -0.196 | 40 % | 4.8 | [-0.43, +0.35] |
| 4H | validation | 11 | -0.064 | -0.127 | -0.247 | 36 % | 3.1 | [-0.64, +0.42] |
| 4H | later (seen) | 20 | +0.416 | +0.369 | +0.285 | 55 % | 3.3 | [-0.14, +0.83] |
| 1H | training | 35 | -0.086 | -0.249 | -0.526 | 31 % | 11.8 | [-0.60, +0.15] |
| 1H | validation | 27 | +0.005 | -0.154 | -0.427 | 41 % | 9.3 | [-0.56, +0.25] |
| 1H | later (seen) | 60 | +0.137 | +0.038 | -0.128 | 47 % | 6.4 | [-0.25, +0.33] |
| 15m | training | 143 | +0.027 | **-0.229** | -0.650 | 37 % | 36.8 | **[-0.42, -0.04]** |
| 15m | validation | 145 | +0.097 | -0.119 | -0.473 | 43 % | 33.3 | [-0.30, +0.07] |
| 15m | later (seen) | 69 | +0.214 | +0.033 | -0.262 | 49 % | 6.9 | [-0.22, +0.29] |
| 5m | training | 114 | +0.035 | **-0.239** | -0.696 | 40 % | 33.6 | **[-0.46, -0.02]** |
| 5m | validation | 78 | +0.020 | -0.241 | -0.677 | 36 % | 19.7 | [-0.49, +0.02] |
| 5m | later (seen) | 29 | -0.046 | -0.366 | -0.900 | 34 % | 10.9 | [-0.73, +0.02] |

**Portfolio simulation in USDT** (Stage 13, one hypothetical 10,000 USDT account per segment, 0.5 % risk; each row is
training / validation / later):

| Run | Trades | Before costs | Net (base costs) | Net (stress costs) |
|---|---|---|---|---|
| 4H | 25 / 11 / 20 | +10.95 / +14.42 / +275.79 | -87.90 / -14.75 / +240.11 | -247.23 / -69.08 / +174.16 |
| 1H | 35 / 27 / 60 | -105.62 / +131.02 / +248.71 | -330.42 / -40.51 / +15.26 | -694.32 / -324.76 / -372.82 |
| 15m | 143 / 145 / 69 | -107.86 / +691.29 / +600.24 | -1,391.15 / -491.89 / +78.85 | -3,169.47 / -2,216.78 / -745.32 |
| 5m | 114 / 78 / 29 | +94.69 / -179.22 / -34.89 | -931.51 / -916.62 / -353.32 | -2,448.22 / -2,027.83 / -862.09 |

Max drawdown under base costs: 15m 14.5 % (training) and 11.3 % (validation); 5m 11.6 % and 9.6 %.

**Decisions** were mostly NO TRADE, as designed: 15m 13,529 of 16,992; 5m 14,098 of 16,416; 1H 1,401 of 2,808;
4H 508 of 1,050. Among the approved decisions, most were skipped while a position on the symbol was open.

**Reading the baseline:**

* **Gross edge.** Before costs the signals are close to zero, about +0.03 R on 5m / 15m in training. There is no
  gross edge for the costs to eat into.
* **Cost drag.** Base costs cost about 0.22-0.27 R per trade on 5m / 15m and about 0.05-0.16 R on 1H / 4H. Stress
  costs cost about 2.5 times as much.
* **Statistical evidence.** On 15m and 5m the negative training result is statistically distinguishable from zero
  (bootstrap; with the independence caveat). The validation results point the same way.
* **4H in November.** The 4H "later" period (+0.37 R, n=20) is the only positive cell with a mean above +0.1 R. Its
  interval includes 0, it is a period already looked at, and its training and validation are negative. It is not
  evidence.

## 6. Factor analysis (training segments, descriptive)

Groups are overlapping and mostly small (n < 30 is flagged). They describe the sample; they are not findings.

* **Exit reason** (all timeframes): stops average -0.7 to -1.1 R, targets +1.6 to +1.7 R, time exits +0.45 to +0.6 R. Targets are hit
  far less often than stops: 15m 22 targets vs 80 stops; 5m 24 vs 67. The win rate of 31-43 % is too low for 1R-3R
  partial targets after costs.
* **Holding time:** losers are quick.
  * 15m: trades shorter than 2 h average -0.83 R (n=44), and 8-24 h average +0.50 R (n=43);
  * 5m: under 2 h -0.67 R (n=66), and 2-8 h +0.36 R (n=48).
  * Stops are hit early: the stop distance sits inside short-term noise.
* **Trend vs side** (15m): trades with the signal timeframe's trend average -0.08 R (n=92), and sideways-trend trades
  -0.49 R (n=51). On 4H the same direction appears with tiny samples (aligned +0.43 R, n=8).
* **Score:** no monotonic relation. 15m by score band 50-59 / 60-69 / 70-79 / 80+: -0.31 / -0.05 / +0.36 / -1.34 R,
  with n 95 / 34 / 10 / 4. The 80+ band is too small and reverses.
* **Volatility:** low-volatility trades are the worst group on 5m, 1H and 4H (-0.69 / -0.46 / -0.47 R, n 9 / 3 / 7),
  but not on 15m (-0.27 R vs normal -0.31 R). Every one of these samples is small. High volatility is not worse than
  normal on any timeframe.
* **Side:** samples are dominated by one side per period (e.g. 5m training: 112 SHORT, 2 LONG), so LONG vs SHORT
  cannot be separated from the market phase.

## 7. Experiments

Each cell gives the training result of the filtered variant: n, the change in mean net R vs the baseline (base costs),
and the filtered mean R under stress costs. Rows on the same timeframe share one baseline (4H n=25, 1H n=35, 15m
n=143, 5m n=114).

| Experiment (one variable) | Hypothesis | 4H | 1H | 15m | 5m |
|---|---|---|---|---|---|
| `min_score_60` | stricter minimum score | n16 -0.048 / -0.23: insufficient | n22 +0.056 / -0.47: insufficient | n79 +0.074 / -0.56: rejected | n91 -0.008 / -0.69: rejected |
| `trend_aligned` | only with the timeframe's trend | n13 **+0.377** / +0.21: insufficient | n22 **+0.205** / -0.32: insufficient | n110 **+0.108** / -0.53: rejected (stress) | n88 +0.053 / -0.62: rejected |
| `higher_timeframe_aligned` | higher-timeframe trend agrees | n13 +0.051 / -0.13: insufficient | n17 -0.108 / -0.63: insufficient | n99 **+0.105** / -0.53: rejected (stress) | n95 -0.010 / -0.68: rejected |
| `no_high_volatility` | skip the top volatility quintile | n23 +0.056 / -0.14: insufficient | n31 **+0.118** / -0.43: rejected (stress) | n118 -0.030 / -0.69: rejected | n77 -0.021 / -0.73: rejected |
| `no_low_volume` | skip the low-volume caution (5m / 15m) | not applicable | not applicable | n133 -0.046 / -0.70: rejected | n111 +0.017 / -0.68: rejected |
| `no_funding_extreme` | avoid paying >= 0.03 % / 8 h | n25 0.000: insufficient | n35 0.000 / -0.53: rejected | n143 0.000 / -0.65: rejected | n114 0.000 / -0.70: rejected |
| `min_reward_risk_2` | best reward/risk after fees >= 2.0 | n25 0.000: insufficient | n35 0.000 / -0.53: rejected | n143 0.000 / -0.65: rejected | n114 0.000 / -0.70: rejected |
| `cooldown_4_bars` | wait 4 bars after an exit | n20 +0.047 / -0.14: insufficient | n29 **+0.177** / -0.35: insufficient | n132 -0.032 / -0.68: rejected | n102 +0.013 / -0.69: rejected |

Bold marks a training gain of at least the +0.10 R bar.

**Why each experiment failed:**

* **The gains that cleared the bar did not survive costs.** On 15m, `trend_aligned` (+0.108 R) and
  `higher_timeframe_aligned` (+0.105 R) cleared the improvement bar, and so did `no_high_volatility` on 1H
  (+0.118 R). All three stayed clearly negative under stress costs (-0.53, -0.53 and -0.43 R), and their base-cost
  means are still negative (-0.12, -0.12, -0.13 R). They make the strategy lose less; they do not make it profitable.
* **Promising gains with too few trades.** `trend_aligned` on 4H (+0.377 R; stress +0.21 R) and 1H (+0.205 R), and
  `cooldown_4_bars` on 1H (+0.177 R), rest on 13-29 trades, below the pre-registered n >= 30. By the protocol they are
  not evidence.
  * Trend alignment is the one direction that helps on three timeframes (4H, 1H, 15m, but not 5m). It is consistent
    with the factor analysis (sideways-trend trades do worst).
  * It is a hypothesis worth testing forward in a new rule version, NOT a result.
* **Filters that did nothing.** `no_funding_extreme` and `min_reward_risk_2` changed nothing:
  * funding beyond 0.03 % / 8 h against the side was rare;
  * every approved setup already exceeds a reward/risk of 2 after fees (the 3R target), so this filter is redundant
    with the existing rules.
* **Not tested, deliberately:**
  * time-of-day filters: there is no hypothesis independent of the data;
  * parameter grids and filter combinations: they overfit a short history.

**Validation figures.** The stored result of every experiment also holds its validation figures, computed alongside
training. The verdict reads them only for training survivors, and there were none.

* Shown for completeness, not as a test: 15m `trend_aligned` -0.017 R vs a validation baseline of -0.119 R (n=102);
  15m `higher_timeframe_aligned` -0.062 R (n=118); 1H `no_high_volatility` +0.088 R (n=22) vs -0.154 R.
* None of these was positive under stress costs on 15m, and every validation number here has been seen. A future
  candidate built on them would need a NEW validation period.

**Selected candidates: none. OOS results: none** (nothing was frozen, and no untouched period exists). Every
experiment row is stored (`research_experiments`), rejected ones included, with its configuration hash, results and
verdict.

## 8. Conclusions

1. **No demonstrated edge, and on 5m / 15m a demonstrated cost problem.** The signals do not predict direction well
   enough before costs, and assumed realistic costs make them lose about a quarter of R per trade.
2. **No filter rescued them** under a protocol that requires surviving stress costs. A rule version must not be
   changed on this evidence: there is no candidate to freeze.
3. **1H and 4H lack data, not just luck.** About 60-90 days of open interest give 25-60 non-overlapping trades per
   segment, so their results are neither good nor bad evidence.
4. **The structure of the losses suggests where research should look next.** These are hypotheses for a new,
   versioned rule set, to be designed WITHOUT this data and tested forward:
   * quick stop-outs dominate;
   * targets are reached rarely;
   * trades in a sideways trend do worst, and trading only with the trend reduced the loss on 4H, 1H and 15m (small
     or still negative samples).

## 9. Limitations

* **Small samples.** 1H / 4H have 11-60 trades per segment, and even 15m / 5m have 69-145. Bootstrap intervals assume
  independent trades and are optimistic.
* **Multiple testing.** Up to 32 experiment-timeframe tests; none passed, but the protocol would still expect a false
  "pass" now and then.
* **Regimes.** Each period is dominated by one market phase (e.g. SHORT-heavy October-November 2026), so a result may
  belong to the regime and not the rule.
* **Data quality.** Clean as stored, with zero gaps, but:
  * there is no macro calendar or news coverage before collection began (`macro_mode=unavailable`);
  * there is no liquidation history;
  * there is no order book.
* **Costs.** Fees follow OKX's published regular tier; spread, slippage and funding fallbacks are assumptions.
  Target fills on a touch are optimistic.
* **Execution.** Next-open market entries and stop-first on ambiguous bars are conservative, but real fills, queue
  position, outages and margin mechanics are not modelled.
* **No untouched out-of-sample period.** Every stored day has been looked at, so the only valid test of any future
  rule change is forward.

## 10. Stage 13.6 — final strategy research (candidate variants)

`app/research/variants.py`, rule set `research-candidates-2`, same protocol as section 4. Every row is stored in
`research_experiments`. Reproduce with `python -m app.research candidates RUN_ID`.

A variant changes ONE thing and never edits the production rules:

* **a filter** on what was known at the decision;
* **the levels:** the risk engine's stop distance scaled, targets at the same R multiples, risk per trade unchanged in
  R, capped by the engine's maximum stop distance;
* **the entry timing:** one bar later, only after a confirming bar.

Outcomes are re-simulated with the Stage 13 simulator on the run's stored bars. Re-simulating the unchanged levels
reproduces all 36,935 stored outcomes of runs 5-8 byte for byte.

| Variant | Hypothesis (fixed before results) | Basis |
|---|---|---|
| `wider_stop_1_5x` | stops are placed inside noise; 1.5x wider (same R targets) helps and costs a third less per R | Stage 13.5: quick stop-outs dominate |
| `confirmation_entry` | entering one bar later, after a bar closing in the trade's direction without touching the stop, avoids immediate stop-outs | same |
| `strong_trend` | trade only when the signal and higher timeframe trends both agree with the side | **post hoc** (13.5 factor analysis of the same training data) |
| `max_cost_0_20r` | skip setups whose estimated round-trip base cost exceeds 0.20 R | **post hoc** (13.5 cost finding) |

**Training results.** Each cell is: filtered n, change in mean net R vs the baseline (base costs), filtered mean R
under stress costs, verdict. Training baselines: 4H n25 -0.054; 1H n35 -0.249; 15m n143 -0.229; 5m n114 -0.239.

| Variant | 4H | 1H | 15m | 5m |
|---|---|---|---|---|
| wider_stop_1_5x | n19 **+0.159** / +0.013: insufficient | n23 **+0.194** / -0.248: insufficient | n123 +0.056 / -0.460: rejected | n82 **+0.164** / -0.388: rejected (stress) |
| confirmation_entry | n20 +0.010 / -0.140: insufficient | n26 **+0.317** / -0.125: insufficient | n109 -0.034 / -0.599: rejected | n86 +0.083 / -0.484: rejected |
| strong_trend | n7 -0.111 / -0.284: insufficient | n12 -0.142 / -0.667: insufficient | n79 **+0.171** / -0.444: rejected (stress) | n73 +0.002 / -0.657: rejected |
| max_cost_0_20r | n25 0.000 / -0.196: insufficient | n29 +0.095 / -0.370: insufficient | n34 +0.079 / -0.395: rejected | n20 +0.123 / -0.359: insufficient |

**Validation** (stored for transparency, NOT a test: the verdict reads it only for training survivors, and there
were none). Each cell is filtered mean R (base) with n, against the validation baseline:

| Variant | 4H (baseline -0.127) | 1H (baseline -0.154) | 15m (baseline -0.119) | 5m (baseline -0.241) |
|---|---|---|---|---|
| wider_stop_1_5x | -0.015 (n9) | -0.213 (n20) | +0.043 (n118; stress -0.190) | -0.048 (n55; stress -0.344) |
| confirmation_entry | -0.081 (n8) | -0.065 (n21) | -0.034 (n113) | -0.216 (n62) |
| strong_trend | -0.061 (n1) | -0.190 (n13) | +0.097 (n84; stress -0.198) | -0.317 (n52) |
| max_cost_0_20r | -0.127 (n11) | -0.117 (n20) | -0.173 (n71) | -0.136 (n21) |

**Stratifications** (`factors RUN --segment in_sample|validation`):

* **Volatility regimes swap sign** between training and validation. For example, on 15m, high volatility is -0.02 R
  in training but -0.32 R in validation, and low volatility is -0.27 R vs +0.03 R.
* **LONG / SHORT cannot be separated from the market phase.** 5m training is 112 SHORT vs 2 LONG; 15m validation is
  138 SHORT vs 7 LONG.
* Neither is a usable filter.

**Findings, stated plainly:**

1. **No variant passed the protocol on any timeframe.** None is statistically credible.
2. **The wider stop is the most consistent direction.** It improved training on all four timeframes and validation
   on three (not 1H). It still loses under stress costs on 1H, 15m and 5m, and its 4H / 1H samples are too small.
   It is stored as the EXPERIMENTAL version `candidate-wider-stop-1`, NOT frozen and NOT forward-tested.
3. **`strong_trend` on 15m reduces the loss** (training +0.171 R, validation +0.097 R), but it is post hoc, negative
   under stress costs, and part of its validation evidence was already published in Stage 13.5.
4. **Rapid stop-outs, sideways markets and cost drag remain the strategy's weaknesses.** No single change fixes them
   after realistic costs.

**Decision (Stage 14):**

* The CURRENT strategy is frozen unchanged as `forward-candidate-1`, **UNVALIDATED — FORWARD OBSERVATION ONLY**,
  and observed on forward data (docs/FORWARD_TESTING.md).
* Nothing here is evidence of profitability.
