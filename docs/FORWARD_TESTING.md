# Forward testing / paper trading (Stage 14)

**What runs:**

* The strategy version `forward-candidate-1`: the CURRENT production signal and risk rules, unchanged, frozen.
* It is evaluated on market data that arrives AFTER its start, with a **SIMULATED** portfolio: hypothetical capital,
  assumed costs, no orders, no real money.
* Its designation is **UNVALIDATED — FORWARD OBSERVATION ONLY**. The historical research (docs/STRATEGY_RESEARCH.md)
  found no measurable edge, and no variant survived the Stage 13.6 protocol. Freezing it proves nothing; it is
  observed to collect untouched evidence.

**What does not exist, on purpose:**

* any exchange order endpoint;
* trading credentials or private keys;
* withdrawals, transfers or leverage execution.

The forward test reads public market data and writes simulated records only. `tests/test_paper_api.py` scans the
package for order or credential code and checks that every `/paper` route is GET.

## Quick reference

```bash
alembic upgrade head                                          # migration 0013: strategy, forward-run, paper tables

# once: store the version (immutable) and open a forward run (decisions for bar closes after now)
python -m app.paper_trading freeze forward-candidate-1
python -m app.paper_trading start forward-candidate-1

# operate: one bounded cycle = incremental collection + decisions + simulated positions + account
AFA_DERIVATIVES_ENABLED=true python -m app.paper_trading tick
# or a bounded loop (never infinite; exit 4 after repeated failures, exit 3 when no run is active)
AFA_DERIVATIVES_ENABLED=true python -m app.paper_trading loop --interval 300 --max-ticks 288 --max-failures 3
# liquidations are a WebSocket stream (OKX serves no history): run it as its own supervised process
AFA_DERIVATIVES_ENABLED=true python -m app.derivatives liquidations-start --symbols BTC-USDT-SWAP,ETH-USDT-SWAP

# inspect (read-only; identical JSON to GET /paper/...)
python -m app.paper_trading status                            # active runs, verdict, key metrics, health
python -m app.paper_trading health                            # ticks, collection, freshness per series
python -m app.paper_trading positions 1 --status all          # simulated positions + events (GET /paper/runs/1/book)
python -m app.paper_trading trades 1 | metrics 1 | breakdown 1 | equity 1 | no-trade 1 | evaluation 1
python -m app.paper_trading decisions 1 --outcome NO_TRADE --limit 20

# end the evaluation period (final; open positions are closed at the last close as `run_stopped`)
python -m app.paper_trading stop 1 --reason "..."
```

**Scheduling.** The project has no scheduler of its own; use cron, systemd or another supervisor.

* Example crontab:
  `*/5 * * * * cd /srv/afa && AFA_DERIVATIVES_ENABLED=true python -m app.paper_trading tick >> tick.log 2>&1`
* A tick is safe to repeat and never runs twice at once (see "Operations").
* A missed tick only delays the next one; nothing is lost. Decisions are then labelled `catch_up` (see below).

## Architecture

```
tick (paper_ticks: lock, heartbeat, outcome)
 ├─ collection: app.research.collect (Stage 13.5) over the existing collectors, a small fixed plan per tick
 │    candles 5m/15m/1h/4h/1d, open interest 5m/15m/1H/4H, settled funding, long/short 5m/1H  -> collection_runs
 └─ for every ACTIVE forward run (errors isolated per run)
      ├─ integrity: stored configuration hash, rule versions available, paper engine version
      ├─ decisions at each due bar close t, in time order          -> forward_decisions (append-only)
      │    app.backtesting.replay.evaluate (production readers + engines, the run's STORED parameters, as_of = t)
      │    + overlays (stop_scale, filters) + portfolio checks (existing position, cooldown, limits, sizing)
      ├─ simulated positions: app.backtesting.simulator.simulate_trade on stored final bars
      │                                                            -> paper_positions + paper_position_events
      └─ account snapshot at the tick                              -> paper_equity
read side: app/paper_trading/views.py -> GET /paper/* (api.py) and `python -m app.paper_trading` (same JSON)
```

Nothing is re-implemented:

* the decision code is the backtest replay's (`evaluate`, split out of `replay_decision` in this stage; backtest
  records are byte-identical);
* sizing is the risk engine's `size_position`;
* fills, costs and funding are the Stage 13 simulator's;
* collection uses the Stage 13.5 collection runs.

`tests/test_paper_trading.py` checks that a forward decision record equals the backtest replay of the same bar.

## Strategy versions (`strategy_versions`)

A version is the complete configuration, materialized once by `freeze`, hashed (SHA-256 of canonical JSON) and
stored. It covers:

* the signal rule versions and every parameter per timeframe;
* the risk rules and parameters;
* overlays;
* entry, exit, stop and take-profit rules;
* the portfolio limits;
* cost scenarios and funding treatment;
* contract specifications;
* data rules;
* the invalidation conditions.

The forward engine reads ONLY the stored configuration, never the current settings, so a later change of settings
cannot silently change a running test. `freeze` refuses a different configuration under an existing name.

| Status | Meaning | Can start a forward run |
|---|---|---|
| `baseline` | the current production rules, the reference | yes |
| `experimental` | a research candidate, not frozen for forward use | **no** |
| `frozen_forward` | frozen candidate: **UNVALIDATED — FORWARD OBSERVATION ONLY** | yes |
| `validated` | reserved: a forward evaluation AND a human review; **no code sets it** | - |
| `retired` | no longer used | no |

Versions stored on 2026-12-01:

| Version | Status | Config hash | What it is |
|---|---|---|---|
| `forward-candidate-1` | frozen_forward | `8357d18b…7c5b` | the current strategy, unchanged |
| `production-baseline-1` | baseline | `a44d292e…861f` | the same rules, labelled as the reference |
| `candidate-wider-stop-1` | experimental | `abffaa35…15db` | stop x1.5 (best Stage 13.6 direction, still negative under stress costs); NOT frozen, NOT forward-tested |

**`forward-candidate-1` in short:**

* **Universe and rules.**
  * BTC-USDT-SWAP and ETH-USDT-SWAP on 5m, 15m, 1H and 4H.
  * Signal rules `signal-rules-intraday-1` (5m / 15m) and `signal-rules-1` (1H / 4H); risk rules `risk-rules-1`.
  * The Stage 13 research mode applies: macro coverage is not required (known event risk still applies), and AI is
    disabled.
* **Outcomes.** LONG / SHORT only when the signal is directional, the risk decision is APPROVED or REDUCED, and
  every portfolio check passes. Anything else is NO TRADE, with its reasons.
* **Entry and exits.**
  * Entry: a simulated market (taker) order at the open of the next bar.
  * Stop: the risk assessment's stop (ATR / structure based, within the timeframe's min / max distance), never moved.
  * Targets: 1R / 2R / 3R, closing 50 / 25 / 25 % of the position.
  * Time exit after 48 (5m), 32 (15m), 48 (1H) or 30 (4H) bars.
* **Sizing and limits.**
  * 0.5 % risk of the simulated REALIZED equity (initial 10,000 USDT), sized by `size_position`.
  * At most 3 concurrent positions, one per symbol, exposure at most 300 % of equity, aggregate risk at most 3 %.
  * No leverage setting and no cooldown: the Stage 13.5 cooldown experiment was rejected, so there is no evidence
    for one.
* **Costs** (assumptions, basis points per fill):
  * base: taker 5, maker 2, spread 2 (half per market fill), slippage 3, stop slippage 5;
  * stress: taker 10, maker 5, spread 5, slippage 10, stop slippage 20.

  The account uses base costs; stress results are reported per trade.
* **Funding.** Stored OKX settled funding while a position is open. Where none is stored yet, the scenario's
  assumed rate is charged against the position (base 0.01 % / 8 h).

## Decisions (`forward_decisions`)

* **Timing.**
  * A decision exists for every bar close `t` of every configured symbol and timeframe, strictly after the run's
    start.
  * Decisions are evaluated in time order (then symbol, then timeframe), at most 2,000 per tick.
  * One row per run, instrument and `t` (unique key): a repeated tick never evaluates a bar twice.
* **Point in time.**
  * The readers see only what was known at `t`: closed FINAL candles, derivatives by their availability time, news by
    first sighting, macro revisions by when they were seen.
  * The bar after `t` is never read for the decision. Unfinished (provisional) candles are never used.
* **Missing data is never filled.**
  * If the decision bar is not stored yet, the run waits up to 10 minutes after `t`; later decisions wait too, to
    keep the order.
  * After that, the decision is recorded as NO TRADE `decision_candle_missing`.
  * An evaluation error is recorded as NO TRADE `evaluation_error`, and the run continues.
* **Catch-up.** A decision evaluated more than one bar after `t` is labelled `catch_up` instead of `live`. It is still
  point in time by availability, but it did not face live delays (e.g. after an outage). The record holds the
  decision candle's ingestion time and the evaluation delay.
* **What a decision stores.**
  * Timestamp, symbol, timeframe, version and hash.
  * The signal: decision, score, quality, coverage, every component with status, score, weight, reason and
    evidence, and the regimes.
  * The risk assessment, the entry, stop and targets.
  * Cost estimates per scenario (entry and stop bps, round trip in R) and the funding rate at the decision with an
    estimate in R.
  * Sizing, the NO TRADE reasons, data freshness, and a SHA-256 snapshot hash of the full signal and risk inputs.
* **NO TRADE is a valid result.** Reasons are grouped into categories:
  * insufficient score; poor reward/risk; high volatility;
  * missing or stale data; funding or crowding; conflicting higher timeframe; event risk;
  * risk limits; existing position; cooldown.

  `python -m app.paper_trading no-trade ID` counts them. Trades are never forced to grow the sample.

## Simulated execution (`paper_positions`, `paper_position_events`)

* **Re-simulation.** A position is re-simulated at every step from the stored final bars that exist at that moment,
  with the Stage 13 simulator.
* **Entry.**
  * The entry is the next bar's open.
  * The position is cancelled if that bar opens beyond the stop or the last target, or is still missing one bar plus
    10 minutes after the decision.
* **Exits.**
  * A gap through the stop fills the remainder at the open.
  * Targets fill at the target price on a touch (limit orders, maker fee).
* **Conservative where data is ambiguous.**
  * A bar that reaches the stop AND a target counts as a STOP for the remainder.
  * Finer bars are NOT used forward, because they can arrive later and would change history.
* **Missing bars.** A missing bar inside an open position stops the simulation at the gap for up to 30 minutes, the
  time it takes collection to fill it. After that the gap is crossed and counted (`data_gaps`).
* **Events are append-only:** entry, take_profit, stop, stop_gap, time_exit, run_stopped, funding, cancelled.
  * If a re-simulation disagrees with stored events (for example a stored bar changed), the position becomes
    `conflict` and is frozen.
  * Nothing is ever rewritten.
* **Reported per position:**
  * entry fill; realized and unrealized PnL (unrealized = liquidation value at the last close after exit costs,
    plus accrued funding);
  * gross / net PnL, fees, spread, slippage, funding;
  * R (net, gross, and net under stress costs);
  * MAE / MFE in R and price, on full bar ranges from the entry bar up to and including the exit bar (an upper
    bound);
  * holding time and exit reason.
* **Portfolio.**
  * One simulated account per run, cash moving when it happens: entry fee at the entry, each exit leg at its exit,
    funding at the final exit.
  * Sizing uses realized equity at the decision.
  * An equity snapshot (realized, mark-to-market, open positions, open risk, exposure) is stored at every tick.

## Strategy integrity

* Every decision row carries the version name and configuration hash.
* Every tick re-verifies the stored configuration against its hash, the availability of its rule versions in the
  build, and the paper engine version. A mismatch **invalidates** the run (final, with the reason); it is never
  silently continued.
* A run is never re-parameterized. Changing anything means a new version name (`freeze` refuses a changed
  configuration under an old name) and a new forward run with its own start time.
* Stopped and invalidated runs are final; reports never merge runs.

**To create a new version and a new evaluation without contaminating the old one:**

1. Add a `Definition` to `app/paper_trading/strategies.py` with a NEW version name. State its evidence; never
   choose its parameters from forward results of a running test.
2. `python -m app.paper_trading freeze NEW` stores it. For research first, use status `experimental`: it cannot
   start.
3. To forward-test it, give it status `frozen_forward`, then `start NEW`. Its decisions begin at its own start;
   earlier forward data of other runs is not its evidence.
4. Optionally `stop` the old run with a reason, so the old period is closed and reported as it was.

## Metrics and evaluation

**`metrics ID`** reports, all SIMULATED:

* closed trades, win rate (Wilson interval), expectancy in R (base costs) with a bootstrap 95 % interval, and the
  expectancy under stress costs;
* net PnL, gross PnL (before costs), costs (fees, spread, slippage) and funding;
* drawdown on the mark-to-market equity, profit factor, average win / loss in R, realized reward/risk, average MAE /
  MFE;
* open positions and unrealized PnL.

**`breakdown ID`** groups by symbol, timeframe, side, regime, higher-timeframe regime, volatility, exit reason, day
and week, with weekly consistency. Groups under 30 trades are labelled descriptive.

**`equity ID`** gives the curve, the maximum drawdown and the daily changes.

**Thresholds** (fixed before any forward result; targets, not guarantees of validity):

| Level | Closed trades | Days | Verdict |
|---|---|---|---|
| below preliminary | < 100 or < 30 days | | **INSUFFICIENT DATA — CONTINUE FORWARD TESTING** |
| preliminary | >= 100 | >= 30 | POSITIVE (interval > 0 AND stress mean > 0) / NEGATIVE (interval < 0) / INCONCLUSIVE |
| stronger | >= 200 | >= 60 (preferably 60-90, several market conditions) | same wording, "STRONGER" |

Even a positive verdict says "NOT VALIDATED, HUMAN REVIEW REQUIRED": **nothing is promoted automatically.**

`evaluation ID` also lists the historical baseline of the same rules (Stage 13.5 research runs, training and
validation, in R) as a reference.

**Statistical caveats** (also in every metrics response):

* Trades are not independent: one market phase dominates a period, so the bootstrap intervals are optimistic.
* Many breakdowns invite multiple-testing errors.
* Costs and fills are assumptions.

## Operations

* **Lock.** A tick holds a lock (`paper_ticks` row `running` with a heartbeat).
  * A second tick refuses to start (exit 3).
  * A tick without a heartbeat for 30 minutes is marked `abandoned` by the next one.
* **Interruption.** Ctrl+C or a crash leaves the run consistent: each decision is stored in its own transaction, and
  the next tick continues after the last stored decision. Positions and equity are recomputed idempotently.
* **Error isolation.**
  * A failing collection item does not stop the others (the tick is `partial`).
  * A failing run does not stop the other runs.
  * An evaluation error is a recorded NO TRADE.
  * OKX rate limits, retries and backoff are handled by the existing collectors.
* **Monitoring.** `health` lists warnings for:
  * the last tick (age, status, consecutive failures) and the last collection run with its failed items;
  * the freshness of every candle, open-interest, funding and long/short series;
  * liquidation stream activity;
  * the case where no run is active.

  `ticks` lists recent ticks with summaries.
* **Exit codes:**

  | Code | Meaning |
  |---|---|
  | 0 | ok |
  | 2 | invalid arguments, unknown id, no database |
  | 3 | refused: integrity, an active run exists, a tick is already running, no active run in a loop |
  | 4 | the tick was partial or failed; the loop stopped after `--max-failures` |
  | 130 | interrupted |

* **Stop, resume, inspect:**
  * stop = `stop ID --reason` (final);
  * resume = simply run `tick` or `loop` again: there is no paused state to lose;
  * inspect = `status`, `health`, `runs`, `run ID` and the read commands above.

## Limitations

* **SIMULATED.** Fills, spread, slippage and funding fallbacks are assumptions; there is no order-book data. Target
  touches are optimistic; stop-first on ambiguous bars is pessimistic.
* **OHLC resolution.** An exit inside a bar is known only when the bar closes; a 4H position's fills are determined
  at 4H closes.
* **Unrealized PnL** uses the last stored close of the position's timeframe.
* **Liquidations.** They are a live WebSocket sample (OKX offers no liquidation history), so they exist only while
  the stream process runs. The signal rules do not require them.
* **Scheduling.** The project does not run a scheduler. Continuous observation needs a persistent host with cron or
  systemd running `tick` (and the liquidation stream).
* **Statistics.** Samples stay small for weeks.
  * In the historical backtests, single timeframes produced roughly 0.6 (4H) to 8 (5m) non-overlapping trades per
    day across both symbols.
  * With one position per symbol across all timeframes, the combined rate is lower, so 100 closed trades likely take
    several weeks. The 30-day minimum applies anyway.

## Status when this stage was completed (2026-12-01)

See the final report of Stage 14 (README) for the run's first observations. They are too few for any conclusion:
**INSUFFICIENT DATA — CONTINUE FORWARD TESTING.**
