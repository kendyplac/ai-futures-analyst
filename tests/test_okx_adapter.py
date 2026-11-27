"""OKX adapter tests.

Parsing tests use REAL responses recorded from www.okx.com (tests/fixtures/okx_real_*.json).
Failure/pagination tests use mocked transports with SYNTHETIC data. Nothing here touches the network.
"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.okx import BAR_MAP, OkxSwapAdapter
from app.market_data.timeframes import Timeframe, to_millis
from app.market_data.universe import select_universe

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 27, 12, 46, tzinfo=UTC)


def real(name: str) -> dict:
    return json.loads((FIX / f"okx_real_{name}.json").read_text())


def make_okx(handler, **kw):
    sleeps: list[float] = []
    kw.setdefault("max_retries", 3)
    kw.setdefault("jitter", 0.0)
    adapter = OkxSwapAdapter(
        client=httpx.Client(base_url="https://okx.test", transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
        clock=lambda: NOW,
        **kw,
    )
    adapter.sleeps = sleeps
    return adapter


def counting(factory):
    calls = []

    def handler(request):
        calls.append(request)
        return factory(len(calls), request)

    handler.calls = calls
    return handler


def routes(mapping):
    """Serve a recorded body per URL path; records requests."""
    return counting(lambda n, r: httpx.Response(200, json=mapping[r.url.path]))


# ------------------------------------------------- real wire format parsing


def test_real_candles_are_parsed_exactly():
    okx = make_okx(routes({"/api/v5/market/candles": real("candles_15m")}))
    candles = okx.fetch_candles("BTC-USDT-SWAP", Timeframe.M15, limit=6)
    assert len(candles) == 6
    assert [c.open_time for c in candles] == sorted(c.open_time for c in candles)  # ascending
    raw_newest = real("candles_15m")["data"][0]
    newest = candles[-1]
    assert to_millis(newest.open_time) == int(raw_newest[0])
    assert newest.open == Decimal(raw_newest[1]) and newest.close == Decimal(raw_newest[4])
    assert newest.volume == Decimal(raw_newest[6])  # base-asset volume, not contracts
    assert newest.quote_volume == Decimal(raw_newest[7])
    assert newest.trade_count is None
    assert newest.exchange == "okx" and newest.source == "okx_rest_v5"
    assert newest.open_time.utcoffset().total_seconds() == 0
    assert (newest.close_time - newest.open_time).total_seconds() == 899.999


def test_unconfirmed_candle_is_provisional_and_confirmed_is_final():
    okx = make_okx(routes({"/api/v5/market/candles": real("candles_15m")}))
    candles = okx.fetch_candles("BTC-USDT-SWAP", Timeframe.M15, limit=6)
    flags = {to_millis(c.open_time): c.is_final for c in candles}
    for row in real("candles_15m")["data"]:
        assert flags[int(row[0])] == (row[8] == "1")
    assert candles[-1].is_final is False  # the real fixture's newest bar was still forming


def test_bar_mapping_uses_utc_daily_bar():
    assert set(BAR_MAP) == set(Timeframe)
    assert BAR_MAP[Timeframe.D1] == "1Dutc"  # plain "1D" opens at 16:00 UTC
    assert BAR_MAP[Timeframe.H1] == "1H" and BAR_MAP[Timeframe.H4] == "4H"
    handler = routes({"/api/v5/market/candles": {"code": "0", "msg": "", "data": []},
                      "/api/v5/market/history-candles": {"code": "0", "msg": "", "data": []}})
    make_okx(handler).fetch_candles("BTC-USDT-SWAP", Timeframe.D1, limit=1)
    assert handler.calls[0].url.params["bar"] == "1Dutc"


def test_real_instruments_filtered_to_active_usdt_crypto_perpetuals():
    okx = make_okx(routes({"/api/v5/public/instruments": real("instruments_subset")}))
    contracts = okx.list_contracts()
    by_id = {c.symbol: c for c in contracts}
    assert by_id["BTC-USDT-SWAP"].asset_class == "crypto" and by_id["BTC-USDT-SWAP"].quote_asset == "USDT"
    assert by_id["AAPL-USDT-SWAP"].asset_class == "equity"
    assert by_id["XAU-USDT-SWAP"].asset_class == "commodity"
    assert by_id["BTC-USD-SWAP"].quote_asset == "USD"
    assert by_id["BTC-USDT-SWAP"].onboard_date.tzinfo is not None
    result = select_universe(
        contracts, ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "AAPL-USDT-SWAP", "XAU-USDT-SWAP", "BTC-USD-SWAP", "NOPE-USDT-SWAP"]
    )
    assert result.selected == ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    assert result.unavailable == {
        "AAPL-USDT-SWAP": "not_crypto(asset_class=equity)",
        "XAU-USDT-SWAP": "not_crypto(asset_class=commodity)",
        "BTC-USD-SWAP": "not_usdt_quoted(quote_asset=USD)",
        "NOPE-USDT-SWAP": "not_listed",
    }


def test_non_live_instrument_is_not_trading():
    body = real("instruments_subset")
    next(x for x in body["data"] if x["instId"] == "BTC-USDT-SWAP")["state"] = "suspend"
    contracts = make_okx(routes({"/api/v5/public/instruments": body})).list_contracts()
    reason = select_universe(contracts, ["BTC-USDT-SWAP"]).unavailable["BTC-USDT-SWAP"]
    assert reason == "not_trading(status=suspend/normal)"


def test_real_ticker_and_all_tickers():
    okx = make_okx(routes({"/api/v5/market/ticker": real("ticker"), "/api/v5/market/tickers": real("tickers_subset")}))
    t = okx.fetch_ticker("BTC-USDT-SWAP")
    raw = real("ticker")["data"][0]
    assert t.last_price == Decimal(raw["last"]) and t.volume_24h_base == Decimal(raw["volCcy24h"])
    assert t.ts.tzinfo is not None and t.symbol == "BTC-USDT-SWAP"
    assert set(okx.fetch_tickers()) == {"BTC-USDT-SWAP", "ETH-USDT-SWAP"}


def test_real_funding_rate():
    f = make_okx(routes({"/api/v5/public/funding-rate": real("funding_rate")})).fetch_funding_rate("BTC-USDT-SWAP")
    raw = real("funding_rate")["data"][0]
    assert f.rate == Decimal(raw["fundingRate"]) and f.rate < 1  # a fraction, not percent
    assert f.funding_time == datetime.fromtimestamp(int(raw["fundingTime"]) / 1000, UTC)
    assert f.next_funding_time is not None and f.next_funding_time > f.funding_time


def test_funding_rate_without_next_time():
    body = real("funding_rate")
    body["data"][0]["nextFundingTime"] = ""
    f = make_okx(routes({"/api/v5/public/funding-rate": body})).fetch_funding_rate("BTC-USDT-SWAP")
    assert f.next_funding_time is None


def test_real_open_interest():
    oi = make_okx(routes({"/api/v5/public/open-interest": real("open_interest")})).fetch_open_interest("BTC-USDT-SWAP")
    raw = real("open_interest")["data"][0]
    assert (oi.contracts, oi.base_amount, oi.usd_value) == (Decimal(raw["oi"]), Decimal(raw["oiCcy"]), Decimal(raw["oiUsd"]))


def test_real_mark_and_index_price():
    okx = make_okx(routes({"/api/v5/public/mark-price": real("mark_price"), "/api/v5/market/index-tickers": real("index_ticker")}))
    m = okx.fetch_mark_price("BTC-USDT-SWAP")
    assert m.mark_price == Decimal(real("mark_price")["data"][0]["markPx"])
    assert m.index_price == Decimal(real("index_ticker")["data"][0]["idxPx"])


def test_index_price_optional_when_exchange_says_not_found():
    def respond(n, request):
        if request.url.path.endswith("index-tickers"):
            return httpx.Response(200, json=real("error_invalid_instrument"))
        return httpx.Response(200, json=real("mark_price"))

    m = make_okx(counting(respond)).fetch_mark_price("BTC-USDT-SWAP")
    assert m.index_price is None and m.mark_price > 0


def test_index_price_failure_other_than_not_found_propagates():
    def respond(n, request):
        if request.url.path.endswith("index-tickers"):
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=real("mark_price"))

    with pytest.raises(ExchangeError) as exc:
        make_okx(counting(respond), max_retries=0).fetch_mark_price("BTC-USDT-SWAP")
    assert exc.value.category is FailureCategory.TIMEOUT


def test_connectivity_and_no_credentials_are_sent():
    handler = routes({"/api/v5/public/time": {"code": "0", "msg": "", "data": [{"ts": str(to_millis(NOW) + 120)}]}})
    report = make_okx(handler).check_connectivity()
    assert report.ok and report.clock_skew_ms == 120
    assert not [h for h in handler.calls[0].headers if h.lower().startswith("ok-access")]


# ----------------------------------------------------------------- errors


def test_real_error_body_http_200_with_code_is_reported_not_retried():
    handler = routes({"/api/v5/market/candles": real("error_invalid_instrument")})
    with pytest.raises(ExchangeError) as exc:
        make_okx(handler).fetch_candles("NOPE-USDT-SWAP", Timeframe.M15, limit=1)
    assert exc.value.category is FailureCategory.HTTP_ERROR and "51001" in exc.value.detail
    assert len(handler.calls) == 1


@pytest.mark.parametrize("body", [[], {"foo": 1}, {"code": "0", "data": "x"}, {"code": "0"}])
def test_malformed_envelope(body):
    handler = counting(lambda n, r: httpx.Response(200, json=body))
    with pytest.raises(ExchangeError) as exc:
        make_okx(handler).list_contracts()
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE and len(handler.calls) == 1


def test_non_json_body():
    with pytest.raises(ExchangeError) as exc:
        make_okx(counting(lambda n, r: httpx.Response(200, content=b"<html>"))).server_time()
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


def test_rate_limit_code_in_body_retries_with_backoff_then_succeeds():
    ok = {"code": "0", "msg": "", "data": [{"ts": "1795783352548"}]}
    busy = {"code": "50011", "msg": "Too Many Requests", "data": []}
    handler = counting(lambda n, r: httpx.Response(200, json=busy if n < 3 else ok))
    okx = make_okx(handler)
    assert okx.server_time().tzinfo is not None
    assert len(handler.calls) == 3 and okx.sleeps == [1.0, 2.0]


def test_http_429_honours_retry_after_and_exhaustion_is_rate_limited():
    handler = counting(lambda n, r: httpx.Response(429, headers={"Retry-After": "5"}))
    okx = make_okx(handler, max_retries=2)
    with pytest.raises(ExchangeError) as exc:
        okx.server_time()
    assert exc.value.category is FailureCategory.RATE_LIMITED and len(handler.calls) == 3
    assert okx.sleeps == [5.0, 5.0]


def test_server_errors_retry_then_succeed():
    ok = {"code": "0", "msg": "", "data": [{"ts": "1795783352548"}]}
    handler = counting(lambda n, r: httpx.Response(502) if n == 1 else httpx.Response(200, json=ok))
    okx = make_okx(handler)
    okx.server_time()
    assert len(handler.calls) == 2


def test_timeout_exhausts_retries_with_exponential_backoff():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    okx = make_okx(handler, max_retries=3)
    with pytest.raises(ExchangeError) as exc:
        okx.server_time()
    assert exc.value.category is FailureCategory.TIMEOUT and okx.sleeps == [1.0, 2.0, 4.0]


@pytest.mark.parametrize(
    ("status", "category"),
    [(451, FailureCategory.REGIONAL_RESTRICTION), (403, FailureCategory.ACCESS_DENIED), (418, FailureCategory.IP_BANNED)],
)
def test_region_and_access_blocks_are_not_retried(status, category):
    handler = counting(lambda n, r: httpx.Response(status, json={"msg": "blocked"}))
    okx = make_okx(handler)
    with pytest.raises(ExchangeError) as exc:
        okx.list_contracts()
    assert exc.value.category is category and len(handler.calls) == 1 and okx.sleeps == []
    assert make_okx(handler).check_connectivity().failure_category is category


def test_compliance_restriction_code_maps_to_regional_restriction():
    body = {"code": "51155", "msg": "local compliance", "data": []}
    with pytest.raises(ExchangeError) as exc:
        make_okx(counting(lambda n, r: httpx.Response(200, json=body))).list_contracts()
    assert exc.value.category is FailureCategory.REGIONAL_RESTRICTION


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.__setitem__(1, "NaN"),
        lambda r: r.__setitem__(2, "1"),  # high below open/close
        lambda r: r.__setitem__(3, "0"),  # zero low
        lambda r: r.__setitem__(6, "-5"),  # negative volume
        lambda r: r.__setitem__(8, "2"),  # invalid confirm flag
        lambda r: r.__setitem__(0, str(int(r[0]) + 1)),  # not aligned to the bar
        lambda r: r.__delitem__(slice(5, None)),  # truncated row
    ],
)
def test_invalid_candle_rows_are_rejected(mutate):
    body = real("candles_15m")
    mutate(body["data"][0])  # mutation of a real row => synthetic invalid data
    with pytest.raises(ExchangeError) as exc:
        make_okx(counting(lambda n, r: httpx.Response(200, json=body))).fetch_candles("BTC-USDT-SWAP", Timeframe.M15, limit=6)
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


def test_every_request_goes_through_the_rate_limiter():
    class Recorder:
        acquired: list[int] = []

        def acquire(self, weight):
            self.acquired.append(weight)
            return 0.0

    rec = Recorder()
    rec.acquired = []
    handler = routes({"/api/v5/public/time": {"code": "0", "msg": "", "data": [{"ts": "1"}]}})
    make_okx(handler, rate_limiter=rec).server_time()
    assert rec.acquired == [1] and len(handler.calls) == 1
    default = make_okx(handler, requests_per_2s=5)._limiter
    assert default._budget == 5 and default._window == 2.0


# ------------------------------------------------------------- pagination

TF = Timeframe.M15
STEP = TF.milliseconds
LATEST = to_millis(datetime(2026, 11, 27, 12, 45, tzinfo=UTC))
RECENT_WINDOW = 450  # bars served by /market/candles (synthetic stand-in for OKX's recent window)


def synthetic_server(total_bars=2000):
    """Mimics OKX paging: newest first, `after` = strictly older than ts, recent vs history split."""
    all_ts = [LATEST - i * STEP for i in range(total_bars)]  # newest first
    log = []

    def serve(n, request):
        p = request.url.params
        recent = request.url.path.endswith("/market/candles")
        cap = 300 if recent else 100
        assert int(p["limit"]) <= cap, "limit above the documented per-request maximum"
        pool = all_ts[:RECENT_WINDOW] if recent else all_ts
        after = int(p["after"]) if "after" in p else None
        rows = [t for t in pool if after is None or t < after][: int(p["limit"])]
        log.append((request.url.path.rsplit("/", 1)[-1], int(p["limit"]), len(rows)))
        data = [[str(t), "100", "102", "98", "101", "50", "0.5", "50", "1" if t != LATEST else "0"] for t in rows]
        return httpx.Response(200, json={"code": "0", "msg": "", "data": data})

    return counting(serve), log, all_ts


def test_pagination_across_recent_and_history_without_duplicates():
    handler, log, all_ts = synthetic_server()
    okx = make_okx(handler)
    candles = okx.fetch_candles("BTC-USDT-SWAP", TF, limit=1000)
    times = [to_millis(c.open_time) for c in candles]
    assert len(times) == len(set(times)) == 1000
    assert times == sorted(times) and times[-1] == LATEST  # newest 1000, ascending
    assert times[0] == all_ts[999]
    kinds = [k for k, _, _ in log]
    assert kinds[:2] == ["candles", "candles"] and "history-candles" in kinds
    assert candles[-1].is_final is False and all(c.is_final for c in candles[:-1])


def test_pagination_respects_start_and_end_window():
    handler, _, all_ts = synthetic_server()
    start = datetime.fromtimestamp(all_ts[699] / 1000, UTC)  # inside history
    end = datetime.fromtimestamp(all_ts[500] / 1000, UTC)
    candles = make_okx(handler).fetch_candles("BTC-USDT-SWAP", TF, start_time=start, end_time=end, limit=1500)
    times = [to_millis(c.open_time) for c in candles]
    assert times == sorted(all_ts[500:700])
    assert len(times) == 200


def test_pagination_stops_when_exchange_has_no_older_data():
    handler, _, _ = synthetic_server(total_bars=520)
    candles = make_okx(handler).fetch_candles("BTC-USDT-SWAP", TF, limit=1500)
    assert len(candles) == 520


def test_pagination_that_does_not_advance_fails_loudly():
    row = ["1795781700000", "100", "102", "98", "101", "50", "0.5", "50", "1"]
    handler = counting(lambda n, r: httpx.Response(200, json={"code": "0", "msg": "", "data": [row] * 3}))
    with pytest.raises(ExchangeError) as exc:
        make_okx(handler).fetch_candles("BTC-USDT-SWAP", TF, end_time=datetime(2026, 11, 27, 12, 45, tzinfo=UTC), limit=10)
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


def test_limit_validation():
    okx = make_okx(routes({}))
    for bad in (0, 1501):
        with pytest.raises(ValueError):
            okx.fetch_candles("BTC-USDT-SWAP", TF, limit=bad)
