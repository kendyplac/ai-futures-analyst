# Scaling plan: 15 → 30 → 50 → 100 instruments (plan, not implemented)

> Collecting data for 100 instruments is a **technical** capacity. It says nothing about profitability: the strategy
> is **UNVALIDATED — FORWARD OBSERVATION ONLY** on every instrument, and a larger universe does not change that.
> The universe is **not** expanded automatically; each step is a separate, approved decision.

## Where we are (measured 2026-12-02, Stage 14.1 load test)

One forward-test tick on a copy of the working database (SQLite), real OKX public data, each tick also advancing the
two-coin run 1. Live ticks right after a 5-minute boundary:

| Instruments | Tick wall time | CPU per tick | Peak memory | HTTP requests per tick | Collection items | Errors |
|---|---|---|---|---|---|---|
| 5 | 31-33 s | 4.8-5.1 s | 106 MB | 61 | 60 / 60 | 0 |
| 10 | 58-64 s | 8.4-10.0 s | 111 MB | 121-131 | 120 / 120 | 0 |
| 15 | 84-100 s | 12.8-17.0 s | 117 MB | 181-196 | 180 / 180 | 0 |

* Catch-up after a 60-minute gap: 79 s (5), 118 s (10), 171 s (15).
* Every response was HTTP 200 (no rate-limit answer); decisions were unique (100 / 210 / 330); no conflict.
* Liquidation WebSocket, 15 instruments, 15 minutes: one connection, no reconnect, no error.

**Observations.**

* Cost grows linearly: about **12 requests and 6 s of wall time per instrument per tick**.
* The tick is **network-bound**, not CPU-bound (CPU is ~15 % of the wall time). All OKX REST calls share ONE
  client-side limiter of 8 requests / 2 s (`AFA_OKX_RATE_LIMIT_REQUESTS_PER_2S`), i.e. at most ~4 requests/s.
* Memory is not a constraint (~1 MB per additional instrument).
* Storage is: a decision record is ~4.6 KB and an instrument produces ~414 decisions a day on 5m / 15m / 1H / 4H,
  i.e. **~1.9 MB per instrument per day** (15 instruments ≈ 29 MB/day ≈ 10 GB/year; 100 ≈ 190 MB/day ≈ 70 GB/year)
  before candles and derivatives.

## Extrapolation with the CURRENT design (one sequential tick every 5 minutes)

| Instruments | Requests / tick | Wall time / tick (est.) | Within a 300 s tick? |
|---|---|---|---|
| 30 | ~360 | ~170-200 s | yes, with little margin for catch-up |
| 50 | ~600 | ~290-330 s | **no** (the limiter alone needs ≥ 150 s; catch-up impossible) |
| 100 | ~1,200 | ~600 s | **no** |

The tick lock prevents overlapping ticks, so an overrun delays decisions (they become `catch_up`) rather than
corrupting data - but the forward test then stops being a live test.

## What each step requires (to be designed and approved per step)

### Step 1: 15 → 30 (feasible with the current design)

* Universe: the next 15 coins chosen by a **fixed, written rule decided in advance** (e.g. OKX USDT-perpetual 24 h
  volume rank on a stated date, excluding stablecoins and non-crypto contracts) - never by backtest results.
* PostgreSQL instead of SQLite (several writers: tick, liquidation stream, collectors).
* A storage / retention policy for `forward_decisions` (size above).
* A 30-instrument load test on a copy, then the gates below.

### Step 2: 30 → 50 (needs design changes)

* Candles from the existing OKX WebSocket stream (Stage 4) instead of REST polling for 5m / 15m; REST only to fill
  gaps.
* Per-endpoint rate limiters set from the OKX documentation of each endpoint (re-checked at the time; statistics
  endpoints such as open-interest / long-short history have lower limits than market data) instead of one global
  limiter.
* Collection as its own scheduled process, separate from the decision tick (the tick then only reads stored data).
* WebSocket capacity check: subscriptions per connection, connections per IP, reconnect storms (measure, do not
  assume).

### Step 3: 50 → 100 (needs a different execution model)

* Parallel decision evaluation (several worker processes, partitioned by instrument) with the same tick lock
  semantics per partition.
* Database capacity: indexes for per-instrument queries, partitioning or archiving of decision records, backup time.
* Monitoring and alerting become mandatory (a silent stall over 100 instruments loses hours of observation).

## Portfolio: competition for positions

The frozen portfolio allows **3 concurrent positions** (one per symbol). With 15 instruments, one hour of the load
test already produced 28 decisions refused for portfolio reasons (17 `existing_position`, 11
`max_concurrent_positions`). At 30-100 instruments most signals would compete for 3 slots, so:

* per-instrument paper results are confounded by which instrument got a slot first;
* raising the limit, or running one run per instrument, changes the strategy's portfolio - it needs a **new
  version**, a new forward run and a written rationale, never an edit of `forward-candidate-1` / `forward-u*-1`.

## Gates for every step (all must hold before the next step)

1. 7 consecutive days at the current step on a persistent host: ≥ 99 % of ticks completed, p95 tick time ≤ 50 % of
   the interval, no rate-limit failure, 0 duplicate decisions, 0 position conflicts, 0 unexplained candle gaps.
2. Every instrument of the next step `ADMISSIBLE` or `ADMISSIBLE_WITH_WARNINGS` (`python -m app.research readiness`)
   with an instrument check no older than 7 days.
3. A load test of the next step on a copy of the database (tick time, requests, memory, WebSocket, error isolation
   with one deliberately invalid instrument, a simulated outage and catch-up).
4. Backups verified by a restore.
5. A human decision, recorded in the roadmap.
