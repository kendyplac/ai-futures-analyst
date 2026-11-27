# Test fixtures

* `binance_451_real_response.json` — a REAL response body recorded from
  `https://fapi.binance.com/fapi/v1/ping` on 2026-11-27 from the build
  environment (HTTP 451, restricted location).
* Everything else used in tests (candles, symbols) is SYNTHETIC, generated in
  `tests/market_helpers.py` with source label `synthetic_test_fixture`. It is
  NOT market data and must never be presented as such.
