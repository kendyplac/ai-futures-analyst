"""Stage 7.5-C.1: horizon analytics API (read-only). SYNTHETIC records saved through the real repository; no network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import app.derivatives.api as api_mod
from app.config import Settings
from app.database import get_engine
from app.derivatives.api import exact_json
from app.derivatives.funding import SOURCE_CURRENT, SOURCE_HISTORY
from app.derivatives.funding_changes import (
    DIFFERENT_SETTLEMENT_CAVEAT,
    PAYMENT_CONVENTION_REFERENCE,
    funding_changes,
)
from app.derivatives.horizon_views import KNOWLEDGE_NOTE
from app.derivatives.liquidation_windows import (
    COVERAGE_CAVEAT,
    SAMPLE_CAVEAT,
    liquidation_windows,
)
from app.derivatives.liquidations_analytics import LIMITATIONS
from app.derivatives.long_short import series_source
from app.derivatives.long_short_changes import long_short_changes
from app.derivatives.models import (
    CoverageInterval,
    FundingKind,
    FundingRateRecord,
    LiquidatedSide,
    LiquidationRecord,
    LongShortMetric,
    LongShortRatioRecord,
    OpenInterestRecord,
    RatioScope,
    Timing,
)
from app.derivatives.oi_price import open_interest_changes
from app.derivatives.open_interest import history_source
from app.derivatives.repository import DerivativesRepository
from app.derivatives.units import (
    ContractSize,
    coin,
    contracts,
    fraction,
    price,
    ratio,
    usd_notional,
)
from app.main import app
from app.market_data.okx_liquidations import SOURCE as LIQ_SOURCE

H = timedelta(hours=1)
M = timedelta(minutes=1)
GRACE = timedelta(minutes=5)
T = datetime(2026, 11, 28, 10, tzinfo=UTC)  # in the past: a valid as_of
SYM = "BTC-USDT-SWAP"
D = Decimal
ENVELOPE = {"exchange", "symbol", "as_of", "series", "parameters", "results", "meaning", "limitations"}


def settings(**kw):
    return Settings(_env_file=None, **kw)


@pytest.fixture
def client(engine, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: settings())
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.repo = DerivativesRepository(engine)
    yield c
    app.dependency_overrides.clear()


def roundtrip(results):
    """What the endpoint must return for these pure results: exact Decimal strings, ISO datetimes."""
    return json.loads(json.dumps(exact_json({k: v.as_dict() for k, v in results.items()})))


def iso(t):
    return t.isoformat()


# ------------------------------------------------------------------ record builders (validated domain records)


def oi_bar(end, value, *, period="1H", seconds=3600, received=None):
    timing = Timing.interval(end - timedelta(seconds=seconds), end, received or end + 10 * M, finality_grace=GRACE)
    v = D(value)
    return OpenInterestRecord("okx", SYM, history_source(period), timing, oi_contracts=contracts(v * 100),
                              oi_coin=coin(v, "BTC"), oi_usd=usd_notional(v * 60000, "USD"))


def ls_bar(end, value, *, dataset="accounts", symbol=SYM, scope=RatioScope.INSTRUMENT, metric=LongShortMetric.ACCOUNTS):
    timing = Timing.interval(end - H, end, end + 10 * M, finality_grace=GRACE)
    return LongShortRatioRecord("okx", symbol, series_source(dataset, "1H"), timing, scope=scope, metric=metric,
                                ratio=ratio(value))


def settled(ft, realized, interval=28800):
    timing = Timing(event_time=ft, available_at=ft + GRACE, received_at=ft + GRACE)
    return FundingRateRecord("okx", SYM, SOURCE_HISTORY, timing, kind=FundingKind.SETTLED, funding_time=ft,
                             rate=fraction("0.0009"), realized_rate=fraction(realized), interval_seconds=interval)


def estimate(observed, rate, funding_time, interval=28800):
    return FundingRateRecord("okx", SYM, SOURCE_CURRENT, Timing.point(observed, observed), kind=FundingKind.ESTIMATE,
                             funding_time=funding_time, rate=fraction(rate), interval_seconds=interval)


def liquidation(t, side, size, px, received=None):
    received = received or t
    timing = Timing(event_time=t, available_at=max(t, received), received_at=received)
    return LiquidationRecord("okx", SYM, LIQ_SOURCE, timing, liquidated_side=side, size=contracts(size),
                             bankruptcy_price=price(px, "USDT", "BTC"), contract_size=ContractSize(D("0.01"), D(1), "BTC"),
                             pos_side=side.value, order_side="sell" if side is LiquidatedSide.LONG else "buy",
                             bankruptcy_loss=D(0))


def coverage(start, last_seen, ended=None, reason=None):
    return CoverageInterval("okx", "liquidations", "SWAP", LIQ_SOURCE, start, last_seen, ended, reason)


# ------------------------------------------------------------------ routes


def test_the_four_routes_are_additive_and_read_only():
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items() if p.startswith("/derivatives")}
    new = {"/derivatives/open-interest/{exchange}/{symbol}/changes", "/derivatives/long-short/{exchange}/{symbol}/changes",
           "/derivatives/funding/{exchange}/{symbol}/changes", "/derivatives/liquidations/{exchange}/{symbol}/windows"}
    old = {"/derivatives/funding/{exchange}/{symbol}", "/derivatives/open-interest/{exchange}/{symbol}",
           "/derivatives/long-short/{exchange}/{symbol}", "/derivatives/liquidations/{exchange}/{symbol}"}
    c2 = {"/derivatives/price-oi/{exchange}/{symbol}/changes"}  # Stage 7.5-C.2
    c3 = {"/derivatives/overview/{exchange}/{symbol}"}  # Stage 7.5-C.3
    assert new | old | c2 | c3 == set(paths) and all(ops == ["get"] for ops in paths.values())


# ------------------------------------------------------------------ open interest


def test_open_interest_changes_envelope_equivalence_and_exact_decimals(client):
    values = [f"{1000 + i * i}.0483000001492" for i in range(30)]  # unique, many digits
    client.repo.save([oi_bar(T - H * (29 - i), v) for i, v in enumerate(values)])
    r = client.get(f"/derivatives/open-interest/okx/{SYM.lower()}/changes", params={"as_of": iso(T)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == ENVELOPE and body["symbol"] == SYM and body["as_of"] == iso(T)
    assert body["series"] == {"timeframe": "1H", "source": history_source("1H"), "period_seconds": 3600, "unit": "coin"}
    max_age = 900 + 3600 + 300  # OI freshness setting + one bar + finality grace
    p = body["parameters"]
    assert (p["max_age_seconds"], p["horizons"], p["knowledge"]) == (max_age, {"1h": 3600, "4h": 14400, "24h": 86400}, "available")
    assert p["lookback_start"] == iso(T - (24 * H + timedelta(seconds=max_age + 3600)))
    rows = client.repo.query("open_interest", exchange="okx", symbol=SYM, as_of=T,
                             start=T - (24 * H + timedelta(seconds=max_age + 3600)),
                             filters={"source": history_source("1H"), "period_seconds": 3600})
    assert body["results"] == roundtrip(open_interest_changes(rows, "1H", as_of=T, max_age_seconds=max_age))
    c24 = body["results"]["24h"]
    assert c24["status"] == "OK" and c24["change"]["to_value"] == values[-1] and c24["change"]["from_value"] == values[5]
    assert isinstance(c24["change"]["absolute"], str) and KNOWLEDGE_NOTE in body["limitations"]
    usd = client.get(f"/derivatives/open-interest/okx/{SYM}/changes", params={"as_of": iso(T), "unit": "usd"}).json()
    assert usd["results"]["1h"]["currency"] == "USD" and usd["series"]["unit"] == "usd"


def test_open_interest_lookback_reaches_the_24h_start_of_the_oldest_still_fresh_series(client):
    max_age = 900 + 3600 + 300
    latest = T - timedelta(seconds=max_age)  # exactly at the freshness limit
    client.repo.save([oi_bar(latest - H * k, str(100 + k)) for k in range(25)])  # latest ... latest - 24h
    body = client.get(f"/derivatives/open-interest/okx/{SYM}/changes", params={"as_of": iso(T)}).json()
    x = body["results"]["24h"]
    assert x["status"] == "OK" and x["change"]["from_time"] == iso(latest - 24 * H) and x["change"]["to_time"] == iso(latest)
    assert body["parameters"]["lookback_start"] == iso(latest - 24 * H - H)  # == the start bar's slot_time
    stale = client.get(f"/derivatives/open-interest/okx/{SYM}/changes", params={"as_of": iso(T + timedelta(seconds=1))}).json()
    assert stale["results"]["1h"]["status"] == "STALE"


def test_open_interest_future_bars_are_never_used(client):
    client.repo.save([oi_bar(T - H * (29 - i), str(100 + i)) for i in range(30)])
    as_of = T - 90 * M  # the bars ending at T - 1h and T are not yet available
    body = client.get(f"/derivatives/open-interest/okx/{SYM}/changes", params={"as_of": iso(as_of)}).json()
    assert body["results"]["1h"]["change"]["to_time"] == iso(T - 2 * H)
    assert all(r["change"] is None or r["change"]["to_time"] <= iso(as_of) for r in body["results"].values())


@pytest.mark.parametrize("params,category", [
    ({"timeframe": "snapshot"}, "invalid_timeframe"), ({"timeframe": "1h"}, "invalid_timeframe"),
    ({"as_of": "2026-11-28T10:00:00"}, "invalid_as_of"), ({"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"),
])
def test_open_interest_validation(client, params, category):
    r = client.get(f"/derivatives/open-interest/okx/{SYM}/changes", params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


def test_open_interest_path_and_enum_validation(client):
    assert client.get("/derivatives/open-interest/okx/BTC-USD/changes").status_code == 422
    assert client.get("/derivatives/open-interest/binance_usdm/BTCUSDT/changes").status_code == 422
    assert client.get(f"/derivatives/open-interest/okx/{SYM}/changes", params={"unit": "lots"}).status_code == 422


# ------------------------------------------------------------------ long / short


def test_long_short_changes_envelope_equivalence_and_zero_share(client):
    ratios = ["1.5"] * 24 + ["0"]  # the latest ratio is 0: long share exactly 0
    client.repo.save([ls_bar(T - H * (24 - i), v) for i, v in enumerate(ratios)])
    body = client.get(f"/derivatives/long-short/okx/{SYM}/changes", params={"as_of": iso(T)}).json()
    assert set(body) == ENVELOPE and body["series"]["dataset"] == "accounts" and body["series"]["metric"] == "accounts"
    max_age = 7200 + 3600 + 300
    assert body["parameters"]["max_age_seconds"] == max_age
    rows = client.repo.query("long_short", exchange="okx", symbol=SYM, as_of=T,
                             start=T - (24 * H + timedelta(seconds=max_age + 3600)),
                             filters={"scope": "instrument", "metric": "accounts",
                                      "source": series_source("accounts", "1H"), "period_seconds": 3600})
    assert body["results"] == roundtrip(long_short_changes(rows, "accounts", "1H", as_of=T, max_age_seconds=max_age))
    share = body["results"]["1h"]["long_share"]
    assert share["to_long_share"] == "0" and share["to_short_share"] == "1" and body["results"]["1h"]["change"]["percent"] == "-100"


def test_long_short_currency_dataset_and_validation(client):
    client.repo.save([ls_bar(T - H * (4 - i), "2", dataset="currency_accounts", symbol="BTC", scope=RatioScope.CURRENCY)
                      for i in range(5)])
    body = client.get("/derivatives/long-short/okx/btc/changes", params={"dataset": "currency_accounts", "as_of": iso(T)}).json()
    assert body["symbol"] == "BTC" and body["results"]["4h"]["status"] == "OK" and body["results"]["24h"]["status"] == "INSUFFICIENT_HISTORY"
    bad_symbol = client.get(f"/derivatives/long-short/okx/{SYM}/changes", params={"dataset": "currency_accounts"})
    assert bad_symbol.status_code == 422 and bad_symbol.json()["error"]["category"] == "invalid_symbol"
    bad_period = client.get("/derivatives/long-short/okx/BTC/changes", params={"dataset": "currency_accounts", "timeframe": "15m"})
    assert bad_period.status_code == 422 and bad_period.json()["error"]["category"] == "invalid_timeframe"
    assert client.get(f"/derivatives/long-short/okx/{SYM}/changes", params={"dataset": "everyone"}).status_code == 422
    empty = client.get("/derivatives/long-short/okx/ETH-USDT-SWAP/changes", params={"as_of": iso(T)}).json()
    assert all(r["status"] == "NO_DATA" and r["change"] is None for r in empty["results"].values())


# ------------------------------------------------------------------ funding


def test_funding_settled_statuses_values_and_reference_are_preserved(client):
    ft = T - 2 * H  # an 8 h grid: T-2h, T-10h, ...
    client.repo.save([settled(ft - 8 * H * k, str(D("0.0001") * (k + 1))) for k in range(6)])
    as_of = ft + 10 * M
    body = client.get(f"/derivatives/funding/okx/{SYM}/changes", params={"as_of": iso(as_of)}).json()
    assert set(body) == ENVELOPE and body["series"] == {"kind": "settled"}
    assert body["parameters"]["max_age_seconds"] == 1800 and body["parameters"]["tolerance_seconds"] is None
    rows = client.repo.query("funding", exchange="okx", symbol=SYM, as_of=as_of, start=as_of - 48 * H,
                             filters={"kind": "settled"})
    assert body["results"] == roundtrip(funding_changes(rows, "settled", as_of=as_of, max_age_seconds=1800))
    r = body["results"]
    assert r["1h"]["status"] == r["4h"]["status"] == "UNSUPPORTED" and "whole number" in r["1h"]["reason"]
    d = r["24h"]
    assert d["status"] == "OK" and d["value_field"] == "realized_rate" and d["change"]["from_value"] == "0.0004"
    assert d["change"]["absolute"] == "-0.0003" and d["basis_points"] == "-3.0000" and d["change"]["percent"] == "-75"
    assert d["payment_convention_reference"] == PAYMENT_CONVENTION_REFERENCE and "annual" not in json.dumps(d).lower()


def test_funding_estimate_uses_the_settings_tolerance_and_keeps_the_caveat(client):
    obs = T - 2 * M
    client.repo.save([estimate(obs, "0.0003", T + 6 * H), estimate(obs - H - 5 * M, "0.0002", T + 6 * H),
                      estimate(obs - 24 * H, "0.0004", T - 2 * H)])
    body = client.get(f"/derivatives/funding/okx/{SYM}/changes", params={"kind": "estimate", "as_of": iso(T)}).json()
    assert body["parameters"]["tolerance_seconds"] == 1800
    rows = client.repo.query("funding", exchange="okx", symbol=SYM, as_of=T, start=T - 48 * H, filters={"kind": "estimate"})
    assert body["results"] == roundtrip(funding_changes(rows, "estimate", as_of=T, max_age_seconds=1800,
                                                        tolerance_seconds=1800))
    one, day = body["results"]["1h"], body["results"]["24h"]
    assert one["status"] == "OK" and one["lag_seconds"] == 300 and one["target_relation"] == "SAME_SETTLEMENT"
    assert day["target_relation"] == "DIFFERENT_SETTLEMENT" and day["caveat"] == DIFFERENT_SETTLEMENT_CAVEAT
    assert day["change"]["percent"] is None and body["results"]["4h"]["status"] == "INSUFFICIENT_HISTORY"


def test_funding_estimate_with_an_unusable_tolerance_setting_is_a_server_configuration_error(client, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: settings(derivatives_freshness_funding_seconds=3600))
    r = client.get(f"/derivatives/funding/okx/{SYM}/changes", params={"kind": "estimate", "as_of": iso(T)})
    assert r.status_code == 500 and r.json()["error"]["category"] == "invalid_configuration"
    ok = client.get(f"/derivatives/funding/okx/{SYM}/changes", params={"kind": "settled", "as_of": iso(T)})
    assert ok.status_code == 200  # the settled path does not use a tolerance


def test_funding_validation(client):
    assert client.get(f"/derivatives/funding/okx/{SYM}/changes", params={"kind": "predicted"}).status_code == 422
    assert client.get("/derivatives/funding/okx/BTC/changes").status_code == 422
    r = client.get(f"/derivatives/funding/okx/{SYM}/changes", params={"as_of": "2026-11-28T10:00:00"})
    assert r.status_code == 422 and r.json()["error"]["category"] == "invalid_as_of"


# ------------------------------------------------------------------ liquidations


def test_liquidation_windows_equivalence_caveats_and_future_exclusion(client):
    long, short = LiquidatedSide.LONG, LiquidatedSide.SHORT
    client.repo.save([liquidation(T - 10 * M, long, "3", "60000"), liquidation(T - 2 * H, short, "1", "61000"),
                      liquidation(T - 20 * M, long, "9", "60000", received=T + M),  # known only after as_of
                      liquidation(T, long, "5", "60000")])  # exactly at as_of: outside [as_of - h, as_of), not read
    client.repo.save_coverage(coverage(T - 30 * H, T))
    body = client.get(f"/derivatives/liquidations/okx/{SYM}/windows", params={"as_of": iso(T)}).json()
    assert set(body) == ENVELOPE and body["series"] == {"dataset": "liquidations", "coverage_scope": "SWAP"}
    p = body["parameters"]
    assert (p["max_silence_seconds"], p["min_coverage"], p["rows_read"], p["coverage_intervals"]) == (300, 0.9, 2, 1)
    rows = client.repo.query("liquidations", exchange="okx", symbol=SYM, as_of=T, start=T - 24 * H, end=T)
    ivs = client.repo.coverage(exchange="okx", dataset="liquidations", scope="SWAP", start=T - 24 * H, end=T, as_of=T)
    assert body["results"] == roundtrip(liquidation_windows(rows, ivs, exchange="okx", symbol=SYM, as_of=T,
                                                            max_silence_seconds=300, min_coverage=0.9))
    one = body["results"]["1h"]
    assert one["status"] == "OK" and one["total"]["events"] == 1 and one["total"]["contracts"] == "3"
    notional = one["long"]["estimated_notional_at_bankruptcy_price"]  # an exact decimal STRING (canonical: "1800")
    assert isinstance(notional, str) and D(notional) == D("0.03") * D(60000) and one["long"]["notional_currency"] == "USDT"
    for x in body["results"].values():
        assert x["caveats"] == [SAMPLE_CAVEAT, COVERAGE_CAVEAT] and x["limitations"] == LIMITATIONS
        assert "partial sample" in x["meaning"] and "not a trading signal" in x["meaning"]


def test_liquidation_windows_partial_coverage_keeps_observed_values(client):
    client.repo.save([liquidation(T - 10 * M, LiquidatedSide.LONG, "2", "60000")])
    client.repo.save_coverage(coverage(T - 30 * M, T))
    x = client.get(f"/derivatives/liquidations/okx/{SYM}/windows", params={"as_of": iso(T)}).json()["results"]["1h"]
    assert x["status"] == "INSUFFICIENT_HISTORY" and x["total"]["events"] == 1 and x["coverage"]["fully_covered"] is False
    nothing = client.get("/derivatives/liquidations/okx/ETH-USDT-SWAP/windows", params={"as_of": iso(T - 48 * H)}).json()
    assert all(r["status"] == "NO_DATA" and r["total"] is None for r in nothing["results"].values())


def test_liquidation_windows_validation(client):
    assert client.get("/derivatives/liquidations/binance_usdm/BTCUSDT/windows").status_code == 422
    assert client.get("/derivatives/liquidations/okx/BTC/windows").status_code == 422
    assert client.get(f"/derivatives/liquidations/okx/{SYM}/windows", params={"as_of": "2999-01-01T00:00:00Z"}).status_code == 422


# ------------------------------------------------------------------ database availability and compatibility

NEW_PATHS = [f"/derivatives/open-interest/okx/{SYM}/changes", f"/derivatives/long-short/okx/{SYM}/changes",
             f"/derivatives/funding/okx/{SYM}/changes", f"/derivatives/liquidations/okx/{SYM}/windows"]


@pytest.mark.parametrize("path", NEW_PATHS)
def test_no_database_or_no_tables_is_503(path, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: settings())
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)  # no tables
    try:
        app.dependency_overrides[get_engine] = lambda: None
        r = TestClient(app).get(path, params={"as_of": iso(T)})
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
        app.dependency_overrides[get_engine] = lambda: bare
        r = TestClient(app).get(path, params={"as_of": iso(T)})
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_error"
    finally:
        app.dependency_overrides.clear()
        bare.dispose()


@pytest.mark.parametrize("path", NEW_PATHS)
def test_new_routes_are_get_only(client, path):
    assert client.post(path).status_code == 405


def test_existing_endpoints_keep_their_contracts(client):
    client.repo.save([oi_bar(T - H * (4 - i), str(100 + i)) for i in range(5)])
    oi = client.get(f"/derivatives/open-interest/okx/{SYM}", params={"timeframe": "1H", "as_of": iso(T)}).json()
    assert {"freshness", "analytics", "rows"} <= set(oi) and "results" not in oi
    fund = client.get(f"/derivatives/funding/okx/{SYM}").json()
    assert {"freshness", "summary", "rows"} <= set(fund) and "results" not in fund
    ls = client.get(f"/derivatives/long-short/okx/{SYM}", params={"as_of": iso(T)}).json()
    assert {"freshness", "analytics", "rows"} <= set(ls)
    liq = client.get(f"/derivatives/liquidations/okx/{SYM}", params={"as_of": iso(T)}).json()
    assert {"analytics", "coverage", "freshness", "limitations"} <= set(liq) and "results" not in liq
