import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.market_data.binance_futures import INTERVAL_MAP, BinanceUsdmAdapter, klines_weight
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.rate_limit import WeightRateLimiter
from app.market_data.timeframes import Timeframe, to_millis
from tests.market_helpers import NOW, kline_row

REAL_451 = json.loads(
    (Path(__file__).parent / "fixtures" / "binance_451_real_response.json").read_text()
)
TF = Timeframe.M15
T0 = to_millis(datetime(2026, 1, 15, 10, 0, tzinfo=UTC))


def make_adapter(handler, **kw):
    """Adapter on a mocked transport. No network access is possible."""
    sleeps: list[float] = []
    kw.setdefault("max_retries", 3)
    kw.setdefault("jitter", 0.0)
    kw.setdefault("backoff_base_seconds", 1.0)
    adapter = BinanceUsdmAdapter(
        client=httpx.Client(
            base_url="https://fapi.test", transport=httpx.MockTransport(handler)
        ),
        sleep=sleeps.append,
        clock=lambda: NOW,
        **kw,
    )
    adapter.sleeps = sleeps
    return adapter


def counting(response_factory):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return response_factory(len(calls), request)

    handler.calls = calls
    return handler


# ------------------------------------------------------------------ success


def test_klines_success_parses_exact_decimals_and_utc():
    handler = counting(lambda n, r: httpx.Response(200, json=[kline_row(T0, TF), kline_row(T0 + TF.milliseconds, TF)]))
    candles = make_adapter(handler).fetch_candles("BTCUSDT", TF, limit=2)
    assert len(candles) == 2
    c = candles[0]
    assert c.open == Decimal("100.00") and c.volume == Decimal("10.500")
    assert c.quote_volume == Decimal("1050.25") and c.trade_count == 42
    assert c.open_time == datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    assert c.open_time.utcoffset().total_seconds() == 0
    assert c.close_time == datetime(2026, 1, 15, 10, 14, 59, 999000, tzinfo=UTC)
    assert c.exchange == "binance_usdm" and c.source == "binance_usdm_rest"
    assert c.is_final is True


def test_request_parameters_use_exchange_interval_mapping():
    handler = counting(lambda n, r: httpx.Response(200, json=[]))
    adapter = make_adapter(handler)
    start = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    end = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)
    adapter.fetch_candles("ETHUSDT", Timeframe.H4, start_time=start, end_time=end, limit=50)
    params = dict(handler.calls[0].url.params)
    assert handler.calls[0].url.path == "/fapi/v1/klines"
    assert params == {
        "symbol": "ETHUSDT",
        "interval": "4h",
        "limit": "50",
        "startTime": str(to_millis(start)),
        "endTime": str(to_millis(end)),
    }


def test_all_timeframes_are_mapped():
    assert set(INTERVAL_MAP) == set(Timeframe)
    assert {tf.value: INTERVAL_MAP[tf] for tf in Timeframe} == {
        "1m": "1m", "5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d",
    }


def test_incomplete_candle_is_marked_provisional():
    current_open = to_millis(TF.floor(NOW))
    handler = counting(lambda n, r: httpx.Response(200, json=[kline_row(current_open - TF.milliseconds, TF), kline_row(current_open, TF)]))
    candles = make_adapter(handler).fetch_candles("BTCUSDT", TF)
    assert [c.is_final for c in candles] == [True, False]


def test_latest_candle():
    current_open = to_millis(TF.floor(NOW))
    handler = counting(lambda n, r: httpx.Response(200, json=[kline_row(current_open, TF)]))
    candle = make_adapter(handler).fetch_latest_candle("BTCUSDT", TF)
    assert candle is not None and candle.is_final is False
    assert dict(handler.calls[0].url.params)["limit"] == "1"


def test_limit_validation_and_weights():
    adapter = make_adapter(counting(lambda n, r: httpx.Response(200, json=[])))
    for bad in (0, 1501):
        with pytest.raises(ValueError):
            adapter.fetch_candles("BTCUSDT", TF, limit=bad)
    assert [klines_weight(n) for n in (1, 99, 100, 499, 500, 1000, 1001, 1500)] == [1, 1, 2, 2, 5, 5, 10, 10]


def test_connectivity_ok_reports_server_time_and_skew():
    server_ms = to_millis(NOW) + 250

    def respond(n, request):
        if request.url.path.endswith("/ping"):
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"serverTime": server_ms})

    report = make_adapter(counting(respond)).check_connectivity()
    assert report.ok and report.clock_skew_ms == 250
    assert report.server_time.tzinfo is not None


def test_list_contracts_parses_metadata():
    payload = {"symbols": [
        {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "contractType": "PERPETUAL",
         "status": "TRADING", "onboardDate": 1569398400000, "pricePrecision": 2, "quantityPrecision": 3},
        {"symbol": "BTCUSDT_260327", "baseAsset": "BTC", "quoteAsset": "USDT",
         "contractType": "CURRENT_QUARTER", "status": "TRADING"},
    ]}
    contracts = make_adapter(counting(lambda n, r: httpx.Response(200, json=payload))).list_contracts()
    assert [c.symbol for c in contracts] == ["BTCUSDT", "BTCUSDT_260327"]
    assert contracts[0].onboard_date == datetime(2019, 9, 25, 8, 0, tzinfo=UTC)
    assert contracts[0].price_precision == 2


# --------------------------------------------------------- invalid response


@pytest.mark.parametrize(
    "body",
    [
        {"unexpected": "object"},
        [[1, 2, 3]],  # row too short
        [kline_row(T0, TF, i1="NaN")],
        [kline_row(T0, TF, i1="abc")],
        [kline_row(T0, TF, i2="90.00")],  # high below open/close
        [kline_row(T0, TF, i3="0")],  # zero price
        [kline_row(T0, TF, i5="-1")],  # negative volume
        [kline_row(T0 + 1, TF)],  # not aligned to the timeframe
        [kline_row(T0, TF, i6=T0 + TF.milliseconds)],  # close outside the period
        [kline_row(T0, TF, i1="1.12345678901")],  # more decimals than we store
        [kline_row(T0, TF, i8="many")],
    ],
)
def test_invalid_klines_raise_malformed_and_are_not_retried(body):
    handler = counting(lambda n, r: httpx.Response(200, json=body))
    with pytest.raises(ExchangeError) as exc:
        make_adapter(handler).fetch_candles("BTCUSDT", TF)
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE
    assert len(handler.calls) == 1


def test_non_json_body_is_malformed():
    handler = counting(lambda n, r: httpx.Response(200, content=b"<html>not json</html>"))
    with pytest.raises(ExchangeError) as exc:
        make_adapter(handler).list_contracts()
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


def test_exchange_info_without_symbols_is_malformed():
    handler = counting(lambda n, r: httpx.Response(200, json={"timezone": "UTC"}))
    with pytest.raises(ExchangeError) as exc:
        make_adapter(handler).list_contracts()
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


# ------------------------------------------------- failures, retry, backoff


def test_timeout_retries_with_exponential_backoff_then_fails():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    adapter = make_adapter(handler, max_retries=3)
    with pytest.raises(ExchangeError) as exc:
        adapter.fetch_candles("BTCUSDT", TF)
    assert exc.value.category is FailureCategory.TIMEOUT
    assert exc.value.attempts == 4
    assert adapter.sleeps == [1.0, 2.0, 4.0]


def test_backoff_is_capped():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    adapter = make_adapter(handler, max_retries=5, backoff_max_seconds=3.0)
    with pytest.raises(ExchangeError):
        adapter.server_time()
    assert adapter.sleeps == [1.0, 2.0, 3.0, 3.0, 3.0]


def test_retry_then_success_on_server_error():
    handler = counting(
        lambda n, r: httpx.Response(503) if n < 3 else httpx.Response(200, json=[kline_row(T0, TF)])
    )
    adapter = make_adapter(handler)
    candles = adapter.fetch_candles("BTCUSDT", TF)
    assert len(candles) == 1 and len(handler.calls) == 3 and adapter.sleeps == [1.0, 2.0]


def test_rate_limit_429_honours_retry_after_then_succeeds():
    handler = counting(
        lambda n, r: httpx.Response(429, headers={"Retry-After": "7"})
        if n == 1
        else httpx.Response(200, json=[])
    )
    adapter = make_adapter(handler)
    assert adapter.fetch_candles("BTCUSDT", TF) == []
    assert adapter.sleeps == [7.0]


def test_rate_limit_429_exhausted_reports_rate_limited():
    handler = counting(lambda n, r: httpx.Response(429))
    with pytest.raises(ExchangeError) as exc:
        make_adapter(handler, max_retries=2).fetch_candles("BTCUSDT", TF)
    assert exc.value.category is FailureCategory.RATE_LIMITED and len(handler.calls) == 3


def test_regional_restriction_451_is_reported_not_retried():
    """Uses the real response body recorded from Binance in a restricted region."""
    handler = counting(lambda n, r: httpx.Response(451, json=REAL_451))
    adapter = make_adapter(handler)
    with pytest.raises(ExchangeError) as exc:
        adapter.fetch_candles("BTCUSDT", TF)
    assert exc.value.category is FailureCategory.REGIONAL_RESTRICTION
    assert exc.value.http_status == 451 and len(handler.calls) == 1 and adapter.sleeps == []
    report = make_adapter(handler).check_connectivity()
    assert not report.ok and report.failure_category is FailureCategory.REGIONAL_RESTRICTION


@pytest.mark.parametrize(
    ("status", "category"),
    [(418, FailureCategory.IP_BANNED), (403, FailureCategory.ACCESS_DENIED), (400, FailureCategory.HTTP_ERROR)],
)
def test_non_retryable_http_errors(status, category):
    handler = counting(lambda n, r: httpx.Response(status, json={"code": -1121, "msg": "Invalid symbol."}))
    with pytest.raises(ExchangeError) as exc:
        make_adapter(handler).fetch_candles("NOPEUSDT", TF)
    assert exc.value.category is category and len(handler.calls) == 1


def test_network_error_is_categorised_and_does_not_leak_details():
    def handler(request):
        raise httpx.ConnectError("could not connect to https://user:secret@proxy.local", request=request)

    with pytest.raises(ExchangeError) as exc:
        make_adapter(handler, max_retries=0).server_time()
    assert exc.value.category is FailureCategory.NETWORK
    assert "secret" not in str(exc.value) and "proxy.local" not in str(exc.value)


# ---------------------------------------------------------- rate limiter


def test_rate_limiter_waits_when_budget_exhausted():
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    limiter = WeightRateLimiter(10, clock=lambda: now[0], sleep=sleep)
    assert limiter.acquire(6) == 0
    assert limiter.acquire(4) == 0
    waited = limiter.acquire(5)  # must wait for the first event to leave the window
    assert waited == pytest.approx(60.0) and sum(slept) == pytest.approx(60.0)
