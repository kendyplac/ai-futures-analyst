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
