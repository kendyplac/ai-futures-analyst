# Test fixtures

* `binance_451_real_response.json` — a REAL response body recorded from
  `https://fapi.binance.com/fapi/v1/ping` on 2026-11-27 from the build
  environment (HTTP 451, restricted location).
* Everything else used in tests (candles, symbols) is SYNTHETIC, generated in
  `tests/market_helpers.py` with source label `synthetic_test_fixture`. It is
  NOT market data and must never be presented as such.

## OKX (REAL recorded responses)

`okx_real_*.json` are REAL responses from `https://www.okx.com` (public API, no keys),
recorded on 2026-11-27 from the build environment (HTTP 200). They are trimmed
(instrument/ticker lists reduced to a few entries; candles to 6 rows) but otherwise
unmodified. They pin the real wire format: envelope `{"code","msg","data"}`, candle row
`[ts, o, h, l, c, vol_contracts, vol_base, vol_quote, confirm]` newest first, errors
returned with HTTP 200 and a non-"0" code. `okx_real_error_invalid_instrument.json` is a
real error body (code 51001).
Anything derived from them in tests (e.g. mutated rows to test validation) is synthetic.

## OKX WebSocket (REAL recorded session)

`okx_ws_real_session.jsonl` — one JSON object per line `{"channel", "t", "raw"}`; `raw` is the
exact text frame received from `wss://ws.okx.com/ws/v5/public` (tickers) or
`.../business` (candle1m) on 2026-11-27 for BTC-USDT-SWAP and ETH-USDT-SWAP, `t` = seconds since
the start of recording. Trimmed to: subscribe acks, a real `pong`, a real error event
(code 60018 for a non-existent instrument), the first ~12 ticker pushes and the candle pushes
around a real 1-minute bar rollover (including the real `confirm = "1"` messages).
Frames are unmodified. Messages the tests build or mutate on top of these are synthetic, and
the `notice` (code 64008) frame is built from the documented format, not recorded.

## OKX funding (REAL recorded responses, Stage 7.1)

* `okx_real_funding_rate_any_subset.json` — REAL response of
  `GET /api/v5/public/funding-rate?instId=ANY` recorded on 2026-11-28 (HTTP 200, 819 rows),
  trimmed to 6 unmodified rows chosen to cover the real variety: BTC-USDT-SWAP and ETH-USDT-SWAP
  (8 h interval), CHIP-USDT-SWAP (4 h), H100-USDT-SWAP (1 h; its real rate -0.0072656820562155
  exceeds the usual +-0.00375 band), BTC-USD-SWAP (inverse) and an X-Perps FUTURES row.
* `okx_real_funding_rate_history.json` — REAL response of
  `GET /api/v5/public/funding-rate-history?instId=BTC-USDT-SWAP&limit=100` recorded on
  2026-11-28, trimmed to the newest 12 unmodified rows (8-hour settlements).
Pages, gaps, errors and other instruments built on top of these in tests are synthetic.

## OKX open interest (REAL recorded responses, Stage 7.2)

* `okx_real_open_interest_swap_subset.json` — REAL response of
  `GET /api/v5/public/open-interest?instType=SWAP` recorded on 2026-11-28 (HTTP 200, 554 rows), trimmed
  to 5 unmodified rows: BTC-USDT-SWAP and ETH-USDT-SWAP (linear), BTC-USD-SWAP (inverse: oiUsd =
  contracts x 100 USD, oiCcy in BTC - a different formula), AAPL-USDT-SWAP (equity) and XAU-USDT-SWAP
  (commodity).
* `okx_real_open_interest_history_1h.json` — REAL response of
  `GET /api/v5/rubik/stat/contracts/open-interest-history?instId=BTC-USDT-SWAP&period=1H&limit=100`
  recorded on 2026-11-28, trimmed to the newest 12 unmodified rows `[ts, oi, oiCcy, oiUsd]`.
* `okx_real_open_interest_history_1d.json` / `..._1dutc.json` — REAL responses (`period=1D` /
  `period=1Dutc`, `limit=2`, BTC-USDT-SWAP, 2026-11-28), unmodified: 1D bars start 16:00 UTC (UTC+8),
  1Dutc bars 00:00 UTC.
Pages, gaps, errors and other instruments built on top of these in tests are synthetic.

## OKX long/short ratios (REAL recorded responses, Stage 7.3)

Recorded on 2026-11-28 at 19:18 UTC (HTTP 200), unmodified rows:
* `okx_real_long_short_accounts_1h.json`: `long-short-account-ratio-contract?instId=BTC-USDT-SWAP&period=1H&limit=5`.
* `okx_real_long_short_top_accounts_1h.json`: `long-short-account-ratio-contract-top-trader` (same parameters).
* `okx_real_long_short_top_positions_1h.json`: `long-short-position-ratio-contract-top-trader` (same parameters).
* `okx_real_long_short_currency_1h.json`: `long-short-account-ratio?ccy=BTC&period=1H`, trimmed to the
  newest 6 of 720 rows (2-decimal values).
* `okx_real_long_short_accounts_1dutc.json`: contract ratio, `period=1Dutc&limit=2` (bars start 00:00 UTC).
* `okx_real_long_short_currency_1d.json`: currency ratio, `period=1D`, trimmed to the newest 3 of 180
  rows (bars start 16:00 UTC).
* `okx_real_long_short_currency_error_period.json`: the real error envelope for `period=4H` on the
  currency endpoint (`51000`).

The newest bar of each response was still open when recorded. Pages, gaps, errors and other symbols
used in the tests are synthetic.

## OKX liquidation stream (REAL recorded session, Stage 7.4)

* `okx_ws_real_liquidations.jsonl` is a REAL 90 s session on `wss://ws.okx.com/ws/v5/public`,
  subscribed to `liquidation-orders` / `instType=SWAP`, recorded on 2026-11-28 from 19:40 UTC. It
  holds 16 unmodified frames, one JSON object per line: `{"received_at_unix": <local receive time>,
  "raw": <frame>}`.
* Contents: the subscription ack, 13 data frames (one liquidation each) and 2 `pong` replies.
* Three of the events (SNXX, SNDK, SOXL) were about 26 h old when delivered: real out-of-order
  delivery.
* Transport failures, malformed frames, batches and other instruments in the tests are synthetic.

## News sources (REAL recorded responses, Stage 8)

`news_*` are REAL, unmodified responses recorded on 2026-11-29 from the build environment with the
generic User-Agent `afa-news/1.0` (HTTP 200; the four feeds answered 304 to a conditional re-request):
* `news_okx_announcements_page1.json` / `news_okx_announcement_types.json` - `https://www.okx.com/api/v5/support/
  announcements` (page 1) and `/announcement-types`. Keyless results are restricted by the request IP: this is the
  set OKX served to the build environment (US/AUS announcement types);
* `news_okx_system_status.json` - `/api/v5/system/status` (no maintenance was scheduled: `data` is empty). The
  maintenance row used in tests (`tests/news_helpers.STATUS_EVENT`) is built from the documented format;
* `news_fed_press_all.xml`, `news_fed_press_monetary.xml` - Federal Reserve Board press-release RSS (public domain);
* `news_cftc_press_general.xml`, `news_cftc_press_enforcement.xml` - CFTC press-release RSS (public domain).
Hostile inputs (XML bombs, external entities, unsafe URLs, malformed rows) and the synthetic items of the news
tests are SYNTHETIC.

## Macro sources (REAL recorded responses, Stage 9)

Recorded on 2026-11-30 from the build environment with a generic User-Agent (HTTP 200; both answered 304 to a
conditional re-request). Federal Reserve Board website content is in the public domain.
* `macro_fed_calendar_2026.json` - `https://www.federalreserve.gov/json/calendar.json`, TRIMMED: the real response
  (551 KB, 2620 event rows and 29 announcements) reduced to its 299 event rows dated 2026 or later, 3 of its undated
  legacy rows and 4 announcements (those of 2019-01 and 2026-01, which hold the "2 p.m. EST" evidence for the time
  zone). Rows are unmodified; the UTF-8 byte-order mark is kept and the JSON re-serialised;
* `macro_fed_openmarket.htm` - `https://www.federalreserve.gov/monetarypolicy/openmarket.htm`, unmodified.
The synthetic calendar rows and rate tables of the macro tests (`tests/macro_helpers.row`, `calendar_body`,
`openmarket_body`) are SYNTHETIC.
