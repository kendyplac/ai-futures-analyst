"""Stage 7.2: OKX open-interest endpoints in the adapter (recorded real responses + synthetic variants)."""

import copy
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.okx import OkxSwapAdapter
from tests.test_okx_adapter import make_okx, real, routes

CUR = "/api/v5/public/open-interest"
HIST = "/api/v5/rubik/stat/contracts/open-interest-history"


def cur_body():
    return copy.deepcopy(real("open_interest_swap_subset"))


def hist_body(name="1h"):
    return copy.deepcopy(real(f"open_interest_history_{name}"))


def test_all_swaps_in_one_request_with_three_separate_units():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=cur_body())

    batch = make_okx(handler).fetch_open_interest_all()
    assert len(calls) == 1 and dict(calls[0].url.params) == {"instType": "SWAP"}
    by = {i.symbol: i for i in batch.items}
    assert batch.rejected == {} and len(by) == 5
    btc = by["BTC-USDT-SWAP"]
    assert btc.contracts == Decimal("3220104.83000001492") and btc.coin == Decimal("32201.0483000001492")
    assert btc.usd == Decimal("1912355856.4404088606896")  # exact, from the string
    assert btc.ts == datetime(2026, 11, 28, 10, 10, 55, 267000, tzinfo=UTC) and btc.ts.tzinfo is UTC
    inv = by["BTC-USD-SWAP"]  # inverse: returned as published, filtered later by the collector
    assert inv.usd == Decimal("682721619.99999996") and inv.coin == Decimal("11501.1424971193297979")


@pytest.mark.parametrize("field, value, reason", [
    ("oi", "NaN", "non-finite oi"), ("oiUsd", "Infinity", "non-finite oiUsd"), ("oiCcy", "-inf", "non-finite oiCcy"),
    ("oi", "12,5", "bad decimal in oi"), ("ts", "", "missing 'ts'"), ("ts", "yesterday", "bad timestamp in ts"),
    ("instId", "", "missing 'instId'"),
])
def test_one_malformed_row_is_reported_and_the_others_kept(field, value, reason):
    body = cur_body()
    body["data"][0][field] = value
    batch = make_okx(routes({CUR: body})).fetch_open_interest_all()
    assert len(batch.items) == 4
    [(label, why)] = batch.rejected.items()
    assert reason in why and label in ("BTC-USDT-SWAP", "<row 0>")


def test_missing_values_stay_missing_never_zero():
    body = cur_body()
    body["data"][0]["oi"] = ""
    body["data"][1].pop("oiCcy")
    body["data"][2]["oiUsd"] = None
    by = {i.symbol: i for i in make_okx(routes({CUR: body})).fetch_open_interest_all().items}
    assert by["BTC-USDT-SWAP"].contracts is None and by["BTC-USDT-SWAP"].coin is not None
    assert by["ETH-USDT-SWAP"].coin is None and by["BTC-USD-SWAP"].usd is None


def test_huge_but_finite_values_pass_the_adapter():
    body = cur_body()
    body["data"][0]["oi"] = "1E+500"
    [btc] = [i for i in make_okx(routes({CUR: body})).fetch_open_interest_all().items if i.symbol == "BTC-USDT-SWAP"]
    assert btc.contracts == Decimal("1E+500")  # rejected later, per row, by the collector (does not fit the column)


@pytest.mark.parametrize("body, items, rejected", [
    ({"code": "0", "msg": "", "data": []}, 0, {}),
    ({"code": "0", "msg": "", "data": [["BTC-USDT-SWAP"]]}, 0, {"<row 0>": "open interest row is not an object"}),
])
def test_empty_and_wrong_row_types(body, items, rejected):
    batch = make_okx(routes({CUR: body})).fetch_open_interest_all()
    assert len(batch.items) == items and batch.rejected == rejected


def test_error_envelope_and_non_json_body():
    with pytest.raises(ExchangeError) as exc:
        make_okx(routes({CUR: {"code": "50011", "msg": "Too Many Requests", "data": []}}), max_retries=0).fetch_open_interest_all()
    assert exc.value.category is FailureCategory.RATE_LIMITED
    with pytest.raises(ExchangeError) as exc:
        make_okx(lambda r: httpx.Response(200, text="<html>maintenance</html>"), max_retries=0).fetch_open_interest_all()
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


# ------------------------------------------------------------------ history


def test_history_page_from_real_1h_bars():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=hist_body())

    end = datetime(2026, 11, 28, 11, tzinfo=UTC)
    bars = make_okx(handler).fetch_open_interest_history("BTC-USDT-SWAP", "1H", end=end, limit=12)
    p = calls[0].url.params
    assert p["instId"] == "BTC-USDT-SWAP" and p["period"] == "1H" and p["limit"] == "12" and int(p["end"]) == 1795863600000
    assert len(bars) == 12 and bars[0].period_start == datetime(2026, 11, 28, 10, tzinfo=UTC)
    assert bars[0].contracts == Decimal("3219465.42000001508") and bars[0].usd == Decimal("1912269094.98282895708268")
    assert bars[0].period_seconds == 3600 and bars[0].source == "okx_rubik_oi_1H"
    assert {(a.period_start - b.period_start).total_seconds() for a, b in zip(bars, bars[1:])} == {3600}


def test_real_daily_bars_utc8_and_utc_alignment():
    d1 = make_okx(routes({HIST: hist_body("1d")})).fetch_open_interest_history("BTC-USDT-SWAP", "1D")
    d1utc = make_okx(routes({HIST: hist_body("1dutc")})).fetch_open_interest_history("BTC-USDT-SWAP", "1Dutc")
    assert [b.period_start.hour for b in d1] == [16, 16] and [b.period_start.hour for b in d1utc] == [0, 0]
    assert d1[0].source != d1utc[0].source and d1[0].period_seconds == d1utc[0].period_seconds == 86400


def test_history_validation():
    ok = make_okx(routes({HIST: hist_body()}))
    for bad in ("7m", "1M", "3M", "1h", ""):
        with pytest.raises(ValueError, match="unsupported period"):
            ok.fetch_open_interest_history("BTC-USDT-SWAP", bad)
    for limit in (0, 101):
        with pytest.raises(ValueError):
            ok.fetch_open_interest_history("BTC-USDT-SWAP", "1H", limit=limit)
    assert set(OkxSwapAdapter.OI_HISTORY_PERIODS) >= {"5m", "15m", "30m", "1H", "2H", "4H", "1D", "1W", "1Dutc"}


@pytest.mark.parametrize("row, error", [
    (["1795860000000", "1"], r"not \[ts, oi, oiCcy, oiUsd\]"), ({"ts": "1"}, r"not \[ts, oi, oiCcy, oiUsd\]"),
    (["", "1", "1", "1"], "without ts"), (["1795860000000", "NaN", "1", "1"], "non-finite oi"),
    (["soon", "1", "1", "1"], "bad timestamp"),
])
def test_malformed_history_rows_fail_the_page(row, error):
    body = {"code": "0", "msg": "", "data": [row]}
    with pytest.raises(ExchangeError, match=error):
        make_okx(routes({HIST: body})).fetch_open_interest_history("BTC-USDT-SWAP", "1H")


def test_history_empty_fields_are_none_and_empty_page():
    body = {"code": "0", "msg": "", "data": [["1795860000000", "3219465.42", "", ""]]}
    [bar] = make_okx(routes({HIST: body})).fetch_open_interest_history("BTC-USDT-SWAP", "1H")
    assert bar.contracts == Decimal("3219465.42") and bar.coin is None and bar.usd is None
    assert make_okx(routes({HIST: {"code": "0", "msg": "", "data": []}})).fetch_open_interest_history("X-USDT-SWAP", "1H") == []
    with pytest.raises(ExchangeError) as exc:
        make_okx(routes({HIST: {"code": "51000", "msg": "Parameter period error", "data": []}}), max_retries=0) \
            .fetch_open_interest_history("BTC-USDT-SWAP", "1H")
    assert exc.value.category is FailureCategory.HTTP_ERROR  # real OKX answer for an invalid period


def test_retry_timeout_and_rate_limiter():
    answers = iter([httpx.Response(503), httpx.Response(200, json=hist_body())])
    ad = make_okx(lambda r: next(answers), max_retries=2)
    assert len(ad.fetch_open_interest_history("BTC-USDT-SWAP", "1H")) == 12 and len(ad.sleeps) == 1

    def slow(request):
        raise httpx.ConnectTimeout("slow", request=request)

    with pytest.raises(ExchangeError) as exc:
        make_okx(slow, max_retries=1).fetch_open_interest_all()
    assert exc.value.category is FailureCategory.TIMEOUT and exc.value.attempts == 2
    ad = make_okx(routes({CUR: cur_body(), HIST: hist_body()}))
    acquired = []
    real_acquire = ad._limiter.acquire
    ad._limiter.acquire = lambda w: (acquired.append(w), real_acquire(w))[1]
    ad.fetch_open_interest_all()
    ad.fetch_open_interest_history("BTC-USDT-SWAP", "1H")
    assert acquired == [1, 1]
