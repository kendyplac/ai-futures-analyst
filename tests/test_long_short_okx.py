"""Stage 7.3: OKX long/short endpoints in the adapter (recorded REAL responses + synthetic variants)."""

import copy
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.okx import OkxSwapAdapter
from tests.test_okx_adapter import make_okx, real, routes

BASE = "/api/v5/rubik/stat/contracts/"
PATHS = {"accounts": BASE + "long-short-account-ratio-contract",
         "top_accounts": BASE + "long-short-account-ratio-contract-top-trader",
         "top_positions": BASE + "long-short-position-ratio-contract-top-trader",
         "currency_accounts": BASE + "long-short-account-ratio"}
FIX = {"accounts": "long_short_accounts_1h", "top_accounts": "long_short_top_accounts_1h",
       "top_positions": "long_short_top_positions_1h", "currency_accounts": "long_short_currency_1h"}
T19 = datetime(2026, 11, 28, 19, tzinfo=UTC)


def body(dataset):
    return copy.deepcopy(real(FIX[dataset]))


def capture():
    calls = []

    def handler(request):
        calls.append(request)
        dataset = next(d for d, p in PATHS.items() if p == request.url.path)
        return httpx.Response(200, json=body(dataset))

    return calls, handler


@pytest.mark.parametrize("dataset, symbol, first", [
    ("accounts", "BTC-USDT-SWAP", "3.015699995514287"), ("top_accounts", "BTC-USDT-SWAP", "2.1547277936962751"),
    ("top_positions", "BTC-USDT-SWAP", "0.8938285482846256"), ("currency_accounts", "BTC", "3.13"),
])
def test_each_endpoint_on_real_recorded_responses(dataset, symbol, first):
    calls, handler = capture()
    bars = make_okx(handler).fetch_long_short_history(dataset, symbol, "1H")
    [req] = calls
    assert req.url.path == PATHS[dataset]
    key = "ccy" if dataset == "currency_accounts" else "instId"
    assert req.url.params[key] == symbol and req.url.params["period"] == "1H"
    assert ("limit" in req.url.params) is (dataset != "currency_accounts")  # the currency endpoint has no limit
    assert bars[0].ratio == Decimal(first) and bars[0].period_start == T19 and bars[0].period_start.tzinfo is UTC
    assert bars[0].dataset == dataset and bars[0].period_seconds == 3600 and bars[0].symbol == symbol
    assert {(a.period_start - b.period_start).total_seconds() for a, b in zip(bars, bars[1:])} == {3600}  # newest first


def test_sources_name_endpoint_and_bar_size():
    ad = make_okx(routes({PATHS["accounts"]: body("accounts"), PATHS["top_accounts"]: body("top_accounts"),
                          PATHS["top_positions"]: body("top_positions"),
                          PATHS["currency_accounts"]: body("currency_accounts")}))
    sources = {d: ad.fetch_long_short_history(d, "BTC" if d == "currency_accounts" else "BTC-USDT-SWAP", "1H")[0].source
               for d in PATHS}
    assert sources == {"accounts": "okx_rubik_ls_contract_1H", "top_accounts": "okx_rubik_ls_top_acct_1H",
                       "top_positions": "okx_rubik_ls_top_pos_1H", "currency_accounts": "okx_rubik_ls_ccy_1H"}
    utc = make_okx(routes({PATHS["accounts"]: real("long_short_accounts_1dutc")})).fetch_long_short_history(
        "accounts", "BTC-USDT-SWAP", "1Dutc")
    assert utc[0].source == "okx_rubik_ls_contract_1Dutc" and utc[0].period_start.hour == 0  # 1Dutc: 00:00 UTC
    d1 = make_okx(routes({PATHS["currency_accounts"]: real("long_short_currency_1d")})).fetch_long_short_history(
        "currency_accounts", "BTC", "1D")
    assert {b.period_start.hour for b in d1} == {16}  # currency 1D bars are UTC+8 aligned (16:00 UTC)


def test_cursor_parameters():
    calls, handler = capture()
    ad = make_okx(handler)
    ad.fetch_long_short_history("accounts", "BTC-USDT-SWAP", "5m", end=T19, limit=3)
    ad.fetch_long_short_history("currency_accounts", "BTC", "1H", begin=datetime(2026, 11, 28, 15, tzinfo=UTC), end=T19)
    p0, p1 = calls[0].url.params, calls[1].url.params
    assert p0["end"] == "1795892400000" and p0["limit"] == "3" and "begin" not in p0
    assert p1["begin"] == "1795878000000" and p1["end"] == "1795892400000" and "limit" not in p1


def test_periods_differ_per_endpoint_and_are_validated_before_any_request():
    calls, handler = capture()
    ad = make_okx(handler)
    for bad in ("4H", "1Dutc", "15m", "1W"):
        with pytest.raises(ValueError, match="unsupported period"):
            ad.fetch_long_short_history("currency_accounts", "BTC", bad)
    for bad in ("1M", "3M", "1Mutc", "7m", "1h", ""):
        with pytest.raises(ValueError, match="unsupported period"):
            ad.fetch_long_short_history("top_positions", "BTC-USDT-SWAP", bad)
    for limit in (0, 101):
        with pytest.raises(ValueError):
            ad.fetch_long_short_history("accounts", "BTC-USDT-SWAP", "1H", limit=limit)
    with pytest.raises(ValueError, match="unknown long/short dataset"):
        ad.fetch_long_short_history("liquidations", "BTC-USDT-SWAP", "1H")
    assert calls == []
    assert set(OkxSwapAdapter.LS_CURRENCY_PERIODS) == {"5m", "1H", "1D"}
    assert {"5m", "15m", "1H", "2H", "4H", "6Hutc", "1D", "1Dutc", "1W", "1Wutc"} <= set(OkxSwapAdapter.LS_CONTRACT_PERIODS)


@pytest.mark.parametrize("row, error", [
    (["1795892400000"], r"not \[ts, ratio\]"), ({"ts": "1"}, r"not \[ts, ratio\]"), (["", "1.2"], "without ts"),
    (["1795892400000", "NaN"], "non-finite ratio"), (["1795892400000", "Infinity"], "non-finite ratio"),
    (["1795892400000", "1,5"], "bad decimal in ratio"), (["soon", "1.2"], "bad timestamp"),
])
def test_malformed_rows_fail_the_page(row, error):
    with pytest.raises(ExchangeError, match=error):
        make_okx(routes({PATHS["accounts"]: {"code": "0", "msg": "", "data": [row]}})).fetch_long_short_history(
            "accounts", "BTC-USDT-SWAP", "1H")


def test_missing_ratio_stays_none_and_extreme_values_pass_the_adapter():
    rows = [["1795892400000", ""], ["1795888800000", None], ["1795885200000", "-1"], ["1795881600000", "1E+500"],
            ["1795878000000", "0"]]
    bars = make_okx(routes({PATHS["accounts"]: {"code": "0", "msg": "", "data": rows}})).fetch_long_short_history(
        "accounts", "BTC-USDT-SWAP", "1H")
    assert [b.ratio for b in bars] == [None, None, Decimal(-1), Decimal("1E+500"), Decimal(0)]  # validated by the collector


def test_empty_page_and_real_error_envelopes():
    empty = {"code": "0", "msg": "", "data": []}
    assert make_okx(routes({PATHS["top_accounts"]: empty})).fetch_long_short_history("top_accounts", "X-USDT-SWAP", "1H") == []
    with pytest.raises(ExchangeError) as exc:  # REAL answer of the currency endpoint to period=4H
        make_okx(routes({PATHS["currency_accounts"]: real("long_short_currency_error_period")}), max_retries=0) \
            .fetch_long_short_history("currency_accounts", "BTC", "1H")
    assert exc.value.category is FailureCategory.HTTP_ERROR and "51000" in exc.value.detail
    for code, category in (("50011", FailureCategory.RATE_LIMITED), ("50030", FailureCategory.HTTP_ERROR),
                           ("51012", FailureCategory.HTTP_ERROR)):
        with pytest.raises(ExchangeError) as exc:
            make_okx(routes({PATHS["currency_accounts"]: {"code": code, "msg": "x", "data": []}}), max_retries=0) \
                .fetch_long_short_history("currency_accounts", "BTC", "1H")
        assert exc.value.category is category
    with pytest.raises(ExchangeError) as exc:
        make_okx(lambda r: httpx.Response(200, text="<html>maintenance</html>"), max_retries=0) \
            .fetch_long_short_history("accounts", "BTC-USDT-SWAP", "1H")
    assert exc.value.category is FailureCategory.MALFORMED_RESPONSE


def test_retry_timeout_and_weighted_rate_limiting():
    answers = iter([httpx.Response(503), httpx.Response(200, json=body("accounts"))])
    ad = make_okx(lambda r: next(answers), max_retries=2)
    assert len(ad.fetch_long_short_history("accounts", "BTC-USDT-SWAP", "1H")) == 5 and len(ad.sleeps) == 1

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ExchangeError) as exc:
        make_okx(slow, max_retries=1).fetch_long_short_history("top_positions", "BTC-USDT-SWAP", "1H")
    assert exc.value.category is FailureCategory.TIMEOUT and exc.value.attempts == 2
    for per_2s, weight in ((8, 2), (20, 5), (40, 10), (3, 1)):
        calls, handler = capture()
        ad = make_okx(handler, requests_per_2s=per_2s)
        acquired = []
        real_acquire = ad._limiter.acquire
        ad._limiter.acquire = lambda w: (acquired.append(w), real_acquire(w))[1]
        ad.fetch_long_short_history("accounts", "BTC-USDT-SWAP", "1H")
        assert acquired == [weight]  # at most ~4 long/short requests per 2 s whatever the global budget (OKX: 5)
