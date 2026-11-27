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
