# Target universe and instrument readiness (Stage 14.1)

> **SIMULATED observation only.** Admitting a coin means the data and the instrument can support paper trading of the
> frozen, **UNVALIDATED** strategy. It says nothing about profitability. No order is ever placed.

## The target universe

Fixed by the owner, in this order (OKX USDT-margined perpetual swaps, `COIN-USDT-SWAP`):

| # | Coin | # | Coin | # | Coin |
|---|---|---|---|---|---|
| 1 | BTC | 6 | DOGE | 11 | ADA |
| 2 | ETH | 7 | ZEC | 12 | LINK |
| 3 | SOL | 8 | HYPE | 13 | LTC |
| 4 | XRP | 9 | NEAR | 14 | AVAX |
| 5 | BNB | 10 | PEPE | 15 | SUI |

It is enabled in **stages**: the first 5, the first 10, all 15 (`app/research/instruments.py`: `TARGET_UNIVERSE`,
`STAGES`). A stage is chosen by its position in this list, never by results. Each stage is its own strategy version
with the SAME rules and parameters as `forward-candidate-1` (only the instruments differ) and its own forward run:

| Version | Coins | Status |
|---|---|---|
| `forward-u5-1` | BTC ETH SOL XRP BNB | frozen_forward, UNVALIDATED, requires admission |
| `forward-u10-1` | + DOGE ZEC HYPE NEAR PEPE | frozen_forward, UNVALIDATED, requires admission |
| `forward-u15-1` | + ADA LINK LTC AVAX SUI | frozen_forward, UNVALIDATED, requires admission |

`python -m app.paper_trading start forward-uN-1` refuses to start while any coin of the stage is NOT ADMISSIBLE. Do
not run the next stage continuously before the previous one has been stable (see "Load").

The contract specifications of the 13 new coins (contract value, lot, minimum size, price step) are those OKX
published on 2026-12-02 (`app/paper_trading/strategies.py`, `INSTRUMENTS`). A version stores the specifications of
its own symbols only: adding coins did not change `forward-candidate-1` (its hash `8357d18b…` is checked by a test).

## Commands

```
# live check (public data only: /public/instruments + /market/books), stored in instrument_checks
AFA_DERIVATIVES_ENABLED=true python -m app.research instruments --check --stage 15 --samples 5 --interval 30
python -m app.research instruments --stage 15        # the stored checks    (GET /research/instruments?stage=15)
python -m app.research readiness --stage 15          # per-coin admission   (GET /research/readiness?stage=15)

# history for new coins (resumable, within hard caps), then readiness again
AFA_DERIVATIVES_ENABLED=true python -m app.research collect --symbols SOL-USDT-SWAP,... \
    --candles 5m=37,15m=101,1h=161,4h=421,1d=801 --open-interest 5m=6,15m=16,1H=61,4H=91 \
    --funding-days 91 --long-short 5m=6,1H=61 --max-items 160 --max-requests 8000
```

## The instrument check

For each instrument (all requests public, nothing ordered):

* the published specification: state, linear / USDT-settled, contract value, lot, minimum size, price step, maximum
  leverage, listing time;
* `--samples` order-book snapshots (400 levels a side): the spread, the price step in bps (the smallest possible
  spread), the depth within 10 bps of the mid, and the cost of a simulated market order of 1k / 5k / 10k / 25k USDT
  walked through the book (half spread + impact, in bps of the mid). Never extrapolated: if the published depth does
  not fill an order, that is reported;
* the comparison with the CONFIGURED cost assumptions: one market fill costs half the spread + slippage = 4 bps in
  the base scenario and 12.5 bps in the stress scenario;
* fees are NOT measured: OKX fee rates need an account (a private endpoint this project never calls). The configured
  assumption (taker 5 bps, maker 2 bps) is reported as such.

Status: `ok`; `warning` (measured cost above the base assumption: base-cost results are optimistic for that coin);
`failed` (above the stress assumption, not live, not linear USDT, incomplete specification, depth insufficient);
`not_listed`.

## Admission rules (fixed before any result)

`READINESS_VERSION = readiness-1`, `ADMISSION_RULES` in `app/research/instruments.py`:

1. Instrument: listed and live, linear, USDT-settled, specification complete, a check no older than 7 days.
2. Costs: the median simulated 10k USDT market order must not exceed the stress assumption (above base: warning).
3. Candles 5m / 15m / 1h / 4h: at least 661 final candles (EMA 200 converged) and no missing candle in the latest
   661. 1d: fewer than 661 is a warning (the 4H higher-timeframe trend is then not converged).
4. Open interest 1H and 4H: final bars in the last 2 / 6 days (1H / 4H decisions require price vs open interest).
   5m / 15m open interest: a warning if missing (recorded only).
5. Funding (settled, last 3 days) and long/short (1H, last 2 days): warnings if missing.
6. Liquidations: informational - the public stream only, no history exists.
7. News: a warning when the news analysis has no entity for the coin (its news is never associated).
8. Backtest and paper results are REPORTED next to the verdict and NEVER used to admit a coin.

Verdicts: `ADMISSIBLE`, `ADMISSIBLE_WITH_WARNINGS`, `NOT_ADMISSIBLE`.

## Forward-test operation changes in Stage 14.1

* **Outage recovery.** The tick reaches back to the newest stored row of every series (+1 day), up to 7 days. A
  longer outage needs `python -m app.research collect` for the gap first.
* **Live vs catch-up.** Trades from decisions evaluated more than one bar late (`catch_up`) are reported separately;
  the forward verdict uses `live` trades only.
* **Context.** With `AFA_MACRO_ENABLED=true` / `AFA_NEWS_ENABLED=true` the tick refreshes the macro calendar every 12
  h and the news every hour (existing collectors and single-instance locks; failures isolated). `health` warns when
  the macro coverage is not OK (event-risk blocks would not apply) or no news was seen within the news window.
* **Atomic tick lock.** Two ticks can no longer start together (PostgreSQL advisory transaction lock; SQLite write
  lock taken first). Before 14.1 four simultaneous starts could all succeed (reproduced, then fixed).
* **Health** watches the symbols of the active runs (any universe size).
* **Backup.** `python -m app.paper_trading backup --to FILE` (SQLite online copy, verified, never overwrites;
  PostgreSQL: `pg_dump`).

## Per-coin backtests (Stage 14.1, frozen rules, 15 coins x 4 timeframes)

Single-coin backtests of the UNCHANGED strategy (same rules, costs and splits as the Stage 13.5 runs 5-8; OKX contract
specifications of 2026-12-02): 60 runs, every one completed. Every number below is a hypothetical simulation on
historical data that has now been examined - **none of these periods is an independent out-of-sample test**, and the
"later" period in particular was already looked at for BTC / ETH. R = result in units of the planned risk; `*` = fewer
than 30 trades (too few for any conclusion). Full per-run data (trades, expectancy in R and USDT, profit factor, win
rate, max drawdown, fees, spread, slippage, data-quality flags, base and stress scenarios):
[results/stage14_1_per_coin_backtests.csv](results/stage14_1_per_coin_backtests.csv).

| Coin | TF | Training: n, R base [95% CI], R stress | Validation: n, R base, R stress | Later (seen): n, R base |
|---|---|---|---|---|
| BTC | 4H | 14*, -0.28 [-0.76; +0.29], -0.46 | 4*, +0.09, -0.03 | 10*, +0.33 |
| ETH | 4H | 11*, +0.20 [-0.38; +0.79], +0.11 | 7*, -0.23, -0.35 | 10*, +0.41 |
| SOL | 4H | 13*, +0.05 [-0.58; +0.70], -0.02 | 5*, +0.06, -0.02 | 9*, +0.11 |
| XRP | 4H | 15*, -0.29 [-0.72; +0.22], -0.38 | 7*, -0.55, -0.65 | 8*, +0.36 |
| BNB | 4H | 15*, -0.38 [-0.83; +0.17], -0.51 | 5*, -0.12, -0.25 | 8*, +0.45 |
| DOGE | 4H | 15*, -0.03 [-0.54; +0.52], -0.11 | 6*, -0.14, -0.23 | 12*, -0.22 |
| ZEC | 4H | 15*, -0.18 [-0.66; +0.37], -0.23 | 5*, +0.72, +0.68 | 10*, -0.03 |
| HYPE | 4H | 13*, +0.02 [-0.58; +0.61], -0.05 | 6*, +0.01, -0.06 | 9*, +0.20 |
| NEAR | 4H | 13*, +0.56 [-0.05; +1.21], +0.53 | 9*, -0.73, -0.78 | 11*, -0.69 |
| PEPE | 4H | 19*, -0.45 [-0.84; -0.04], -0.51 | 9*, +0.22, +0.18 | 9*, -0.13 |
| ADA | 4H | 13*, +0.00 [-0.51; +0.58], -0.06 | 5*, +0.57, +0.50 | 10*, -0.16 |
| LINK | 4H | 16*, -0.15 [-0.69; +0.38], -0.22 | 8*, -0.42, -0.50 | 10*, +0.01 |
| LTC | 4H | 15*, -0.04 [-0.61; +0.55], -0.12 | 5*, -0.05, -0.13 | 9*, +0.32 |
| AVAX | 4H | 15*, +0.26 [-0.33; +0.89], +0.20 | 4*, +0.63, +0.58 | 8*, -0.12 |
| SUI | 4H | 14*, +0.18 [-0.45; +0.79], +0.13 | 7*, -0.14, -0.21 | 8*, +0.24 |
| BTC | 1H | 17*, -0.51 [-0.92; -0.05], -0.86 | 12*, -0.13, -0.45 | 31, +0.09 |
| ETH | 1H | 18*, +0.11 [-0.43; +0.65], -0.10 | 15*, -0.12, -0.35 | 29*, -0.01 |
| SOL | 1H | 20*, -0.10 [-0.55; +0.37], -0.30 | 12*, +0.11, -0.06 | 30, -0.12 |
| XRP | 1H | 21*, -0.23 [-0.71; +0.31], -0.44 | 14*, -0.16, -0.35 | 27*, +0.15 |
| BNB | 1H | 20*, -0.16 [-0.65; +0.34], -0.47 | 20*, -0.87, -1.19 | 24*, +0.27 |
| DOGE | 1H | 17*, -0.08 [-0.61; +0.48], -0.25 | 11*, +0.04, -0.14 | 28*, +0.03 |
| ZEC | 1H | 15*, +0.16 [-0.34; +0.67], +0.08 | 13*, -0.09, -0.17 | 21*, +0.23 |
| HYPE | 1H | 16*, +0.40 [-0.11; +0.89], +0.24 | 15*, -0.12, -0.26 | 31, +0.18 |
| NEAR | 1H | 13*, -0.02 [-0.56; +0.60], -0.09 | 14*, +0.10, +0.01 | 30, -0.32 |
| PEPE | 1H | 18*, +0.16 [-0.37; +0.68], +0.04 | 17*, -0.11, -0.21 | 30, -0.12 |
| ADA | 1H | 16*, -0.04 [-0.61; +0.66], -0.16 | 10*, +0.50, +0.37 | 29*, +0.04 |
| LINK | 1H | 14*, +0.19 [-0.38; +0.78], +0.05 | 17*, -0.42, -0.58 | 32, -0.25 |
| LTC | 1H | 16*, +0.31 [-0.23; +0.83], +0.15 | 13*, +0.11, -0.04 | 26*, +0.14 |
| AVAX | 1H | 14*, +0.18 [-0.35; +0.68], +0.06 | 12*, +0.02, -0.11 | 29*, +0.02 |
| SUI | 1H | 23*, -0.21 [-0.66; +0.25], -0.32 | 14*, -0.37, -0.50 | 33, -0.14 |
| BTC | 15m | 65, -0.27 [-0.53; +0.01], -0.75 | 67, -0.20, -0.60 | 35, +0.08 |
| ETH | 15m | 78, -0.22 [-0.47; +0.02], -0.59 | 78, -0.04, -0.35 | 34, -0.01 |
| SOL | 15m | 90, -0.20 [-0.42; +0.02], -0.53 | 96, -0.07, -0.38 | 25*, +0.19 |
| XRP | 15m | 83, -0.13 [-0.38; +0.11], -0.42 | 96, -0.15, -0.47 | 27*, -0.04 |
| BNB | 15m | 66, -0.25 [-0.53; +0.04], -0.69 | 63, +0.05, -0.33 | 34, +0.02 |
| DOGE | 15m | 90, -0.18 [-0.39; +0.06], -0.47 | 96, -0.03, -0.32 | 34, -0.15 |
| ZEC | 15m | 81, -0.07 [-0.31; +0.20], -0.22 | 63, +0.12, -0.02 | 27*, +0.05 |
| HYPE | 15m | 81, -0.03 [-0.27; +0.20], -0.32 | 77, +0.02, -0.23 | 31, -0.04 |
| NEAR | 15m | 73, -0.01 [-0.28; +0.26], -0.15 | 66, -0.14, -0.30 | 29*, -0.18 |
| PEPE | 15m | 66, -0.01 [-0.27; +0.24], -0.20 | 56, -0.11, -0.29 | 27*, +0.12 |
| ADA | 15m | 84, -0.18 [-0.39; +0.03], -0.38 | 101, -0.04, -0.29 | 36, -0.10 |
| LINK | 15m | 99, -0.08 [-0.28; +0.13], -0.33 | 91, -0.17, -0.45 | 34, -0.19 |
| LTC | 15m | 89, -0.00 [-0.25; +0.22], -0.27 | 100, -0.02, -0.30 | 34, -0.21 |
| AVAX | 15m | 75, -0.00 [-0.24; +0.23], -0.24 | 83, +0.05, -0.19 | 40, +0.03 |
| SUI | 15m | 101, -0.15 [-0.36; +0.06], -0.35 | 88, -0.16, -0.40 | 36, +0.16 |
| BTC | 5m | 55, -0.31 [-0.62; +0.00], -0.79 | 41, -0.24, -0.70 | 13*, -0.39 |
| ETH | 5m | 59, -0.18 [-0.47; +0.15], -0.61 | 37, -0.24, -0.65 | 16*, -0.35 |
| SOL | 5m | 70, -0.13 [-0.40; +0.14], -0.53 | 34, -0.06, -0.41 | 17*, -0.33 |
| XRP | 5m | 78, -0.19 [-0.45; +0.06], -0.60 | 35, -0.41, -0.82 | 15*, -0.42 |
| BNB | 5m | 45, +0.01 [-0.34; +0.33], -0.44 | 33, -0.04, -0.50 | 10*, -0.66 |
| DOGE | 5m | 72, -0.17 [-0.42; +0.11], -0.58 | 40, -0.24, -0.64 | 16*, -0.34 |
| ZEC | 5m | 59, -0.17 [-0.47; +0.11], -0.45 | 32, +0.27, +0.02 | 24*, -0.05 |
| HYPE | 5m | 75, -0.16 [-0.43; +0.12], -0.52 | 34, +0.08, -0.20 | 21*, -0.04 |
| NEAR | 5m | 59, -0.17 [-0.46; +0.14], -0.46 | 26*, -0.00, -0.27 | 25*, -0.40 |
| PEPE | 5m | 54, -0.18 [-0.48; +0.13], -0.46 | 38, -0.30, -0.60 | 24*, -0.25 |
| ADA | 5m | 76, -0.14 [-0.41; +0.13], -0.53 | 35, -0.14, -0.48 | 29*, -0.41 |
| LINK | 5m | 65, -0.30 [-0.56; -0.01], -0.69 | 38, -0.38, -0.77 | 17*, -0.20 |
| LTC | 5m | 70, -0.10 [-0.36; +0.17], -0.50 | 38, -0.15, -0.56 | 14*, -0.55 |
| AVAX | 5m | 56, -0.19 [-0.48; +0.12], -0.53 | 42, -0.38, -0.78 | 22*, -0.38 |
| SUI | 5m | 71, -0.34 [-0.60; -0.06], -0.73 | 43, -0.23, -0.61 | 20*, -0.28 |

**What the 60 runs show** (base costs unless stated; a cell counts coins):

| Timeframe | Training negative | Training 95 % interval wholly < 0 | wholly > 0 | Positive under STRESS in training / validation | Positive in training AND validation (base / stress) | Training samples < 30 trades |
|---|---|---|---|---|---|---|
| 4H | 8 / 15 | 1 | 0 | 4 / 4 | 4 / 1 | 15 |
| 1H | 8 / 15 | 1 | 0 | 6 / 2 | 2 / 0 | 15 |
| 15m | 15 / 15 | 0 | 0 | 0 / 0 | 0 / 0 | 0 |
| 5m | 14 / 15 | 2 | 0 | 0 / 1 | 0 / 0 | 0 |

* **15m and 5m** (15m: 56-101 trades per coin in training and in validation; 5m: 45-78 in training, 26-43 in
  validation): the strategy loses after costs on every coin. Training is
  at or below zero on 15 / 15 coins (15m) and 14 / 15 (5m); under STRESS costs every coin is negative in training on
  both timeframes. Before costs the 15m signals are near zero to slightly positive (about 0 to +0.2 R): the assumed
  costs remove that.
* **1H and 4H**: 4-33 trades per segment - far too few. The few cells that look positive (e.g. AVAX 4H: +0.26 R in 15
  training trades, +0.63 R in 4 validation trades) are what about 60 comparisons produce by chance, and are NOT a
  reason to select a coin. Results are reported, never used for admission.
* Nothing here changes the status: **UNVALIDATED - FORWARD OBSERVATION ONLY**. No coin has shown an edge.
* Integrity: each coin x timeframe uses its first completed run. Three accidental duplicate runs (an operator error
  while editing the job runner) were stopped before completion and two runs interrupted by a container restart are
  ignored; they remain in the research database with status `running`.

Scaling beyond 15 instruments (30 / 50 / 100) is planned, not implemented: [SCALING.md](SCALING.md).

## Limitations

* Spread and depth are snapshots at the time of the check; liquidity changes during the day and in fast markets.
  Stop-fill slippage in fast markets cannot be measured from snapshots.
* Fees are assumptions (no account endpoint is used).
* OKX serves about 1,440 bars of open interest / long-short per period (5m: about 5 days) and 90 days of 4H open
  interest and settled funding; longer histories do not exist from this source.
* Liquidations exist only while the stream runs.
* The news analysis has no entity for ZEC and HYPE; NEAR, LINK, ADA and SUI are ambiguous tickers (matched only in
  unambiguous forms).
* Macro covers Federal Reserve events only (BLS sources are unavailable: CPI / employment are not known).
