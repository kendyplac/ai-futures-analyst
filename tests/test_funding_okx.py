"""Stage 7.1: OKX funding endpoints in the adapter (recorded real responses + synthetic variants, no network)."""

import copy
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.timeframes import from_millis
from tests.test_okx_adapter import make_okx, real, routes

ANY = "/api/v5/public/funding-rate"
HIST = "/api/v5/public/funding-rate-history"


def any_body():
    return copy.deepcopy(real("funding_rate_any_subset"))


def hist_body():
    return copy.deepcopy(real("funding_rate_history"))


def test_current_funding_of_all_instruments_in_one_request():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=any_body())

    batch = make_okx(handler).fetch_funding_rates_all()
    assert len(calls) == 1 and calls[0].url.params["instId"] == "ANY"
    by = {s.symbol: s for s in batch.items}
    assert batch.rejected == {} and len(by) == 6
    btc = by["BTC-USDT-SWAP"]
    assert btc.rate == Decimal("0.0000481744138886")  # exact, from the string
    assert btc.funding_time == datetime(2026, 11, 28, 16, 0, tzinfo=UTC)
    assert btc.prev_funding_time == datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    assert btc.next_funding_time == datetime(2026, 11, 29, 0, 0, tzinfo=UTC)
    assert btc.settled_rate == Decimal("0.0000361273158726") and btc.settle_state == "settled"
    assert btc.ts.tzinfo is UTC and btc.method == "current_period" and btc.inst_type == "SWAP"
    hours = {s.symbol: (s.funding_time - s.prev_funding_time).total_seconds() / 3600 for s in batch.items}
    assert hours["CHIP-USDT-SWAP"] == 4 and hours["H100-USDT-SWAP"] == 1 and hours["ETH-USDT-SWAP"] == 8
    assert by["H100-USDT-SWAP"].rate == Decimal("-0.0072656820562155")
    assert by["XAU-USD_UM_XPERP-310502"].inst_type == "FUTURES"  # returned; filtered later by the collector


@pytest.mark.parametrize("mutate, reason", [
    (lambda r: r.pop("fundingRate"), "missing 'fundingRate'"),
    (lambda r: r.update(fundingRate=""), "missing 'fundingRate'"),  # empty is missing, never zero
    (lambda r: r.update(fundingRate="abc"), "bad decimal in fundingRate"),
    (lambda r: r.update(fundingRate="NaN"), "non-finite fundingRate"),
    (lambda r: r.update(fundingTime="soon"), "bad timestamp in fundingTime"),
    (lambda r: r.pop("ts"), "missing 'ts'"),
    (lambda r: r.update(instId=""), "missing 'instId'"),
])
def test_one_malformed_row_is_reported_without_discarding_the_others(mutate, reason):
    body = any_body()
    mutate(body["data"][0])  # BTC-USDT-SWAP (or its instId)
    batch = make_okx(routes({ANY: body})).fetch_funding_rates_all()
    assert len(batch.items) == 5
    [(label, why)] = batch.rejected.items()
    assert reason in why and label in ("BTC-USDT-SWAP", "<row 0>")


def test_optional_fields_stay_missing():
    body = any_body()
    row = body["data"][0]
    row["prevFundingTime"], row["nextFundingTime"], row["settFundingRate"], row["method"] = "", None, "", ""
    snap = next(s for s in make_okx(routes({ANY: body})).fetch_funding_rates_all().items if s.symbol == "BTC-USDT-SWAP")
    assert snap.prev_funding_time is None and snap.next_funding_time is None
    assert snap.settled_rate is None and snap.method is None


@pytest.mark.parametrize("body", [
    {"code": "0", "msg": "", "data": []},
    {"code": "0", "msg": "", "data": ["not an object"]},
])
def test_empty_and_non_object_rows(body):
    batch = make_okx(routes({ANY: body})).fetch_funding_rates_all()
    assert batch.items == [] and (batch.rejected == {} if not body["data"] else batch.rejected == {"<row 0>": "funding row is not an object"})


@pytest.mark.parametrize("body, category", [
    ({"code": "51001", "msg": "Instrument ID does not exist", "data": []}, FailureCategory.HTTP_ERROR),
    ({"unexpected": True}, FailureCategory.MALFORMED_RESPONSE),
])
def test_error_envelopes(body, category):
    with pytest.raises(ExchangeError) as exc:
        make_okx(routes({ANY: body}), max_retries=0).fetch_funding_rates_all()
    assert exc.value.category is category


def test_history_page_parses_settlements_in_utc():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=hist_body())

    after = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)
    rows = make_okx(handler).fetch_funding_rate_history("BTC-USDT-SWAP", after=after, limit=12)
    p = calls[0].url.params
    assert p["instId"] == "BTC-USDT-SWAP" and p["limit"] == "12" and int(p["after"]) == 1795856400000
    assert len(rows) == 12 and rows[0].funding_time == from_millis(1795852800000) == datetime(2026, 11, 28, 8, tzinfo=UTC)
    assert rows[0].rate == rows[0].realized_rate == Decimal("0.0000361273158726")
    assert all(r.funding_time.tzinfo is UTC for r in rows)
    gaps = {(a.funding_time - b.funding_time).total_seconds() for a, b in zip(rows, rows[1:])}
    assert gaps == {8 * 3600}  # real BTC history: 8-hour settlements, newest first


def test_history_validation():
    ok = make_okx(routes({HIST: hist_body()}))
    with pytest.raises(ValueError):
        ok.fetch_funding_rate_history("BTC-USDT-SWAP", limit=401)
    with pytest.raises(ValueError):
        ok.fetch_funding_rate_history("BTC-USDT-SWAP", limit=0)
    with pytest.raises(ExchangeError, match="another instrument"):
        ok.fetch_funding_rate_history("ETH-USDT-SWAP")
    body = hist_body()
    body["data"][3]["realizedRate"] = ""
    rows = make_okx(routes({HIST: body})).fetch_funding_rate_history("BTC-USDT-SWAP")
    assert rows[3].realized_rate is None and rows[3].rate is not None  # missing stays missing
    body["data"][4]["fundingRate"] = "0x12"
    with pytest.raises(ExchangeError, match="bad decimal"):
        make_okx(routes({HIST: body})).fetch_funding_rate_history("BTC-USDT-SWAP")
    assert make_okx(routes({HIST: {"code": "0", "msg": "", "data": []}})).fetch_funding_rate_history("BTC-USDT-SWAP") == []


def test_retry_after_server_error_and_rate_limit_code():
    answers = iter([httpx.Response(500), httpx.Response(200, json={"code": "50011", "msg": "Too Many Requests", "data": []}),
                    httpx.Response(200, json=hist_body())])
    adapter = make_okx(lambda request: next(answers), max_retries=3)
    assert len(adapter.fetch_funding_rate_history("BTC-USDT-SWAP")) == 12
    assert len(adapter.sleeps) == 2  # two backoff sleeps, exponential


def test_timeouts_are_retried_then_reported():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    adapter = make_okx(handler, max_retries=2)
    with pytest.raises(ExchangeError) as exc:
        adapter.fetch_funding_rates_all()
    assert exc.value.category is FailureCategory.TIMEOUT and exc.value.attempts == 3


def test_every_request_goes_through_the_rate_limiter():
    adapter = make_okx(routes({ANY: any_body(), HIST: hist_body()}))
    acquired = []
    real_acquire = adapter._limiter.acquire
    adapter._limiter.acquire = lambda w: (acquired.append(w), real_acquire(w))[1]
    adapter.fetch_funding_rates_all()
    adapter.fetch_funding_rate_history("BTC-USDT-SWAP")
    assert acquired == [1, 1]
