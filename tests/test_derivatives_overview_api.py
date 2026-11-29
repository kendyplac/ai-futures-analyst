"""Stage 7.5-C.3: derivatives overview API (read-only). SYNTHETIC records and candles saved through the real
repositories; no network."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

import app.derivatives.api as api_mod
import app.derivatives.horizon_views as hv
from app.config import Settings
from app.database import Base, get_engine
from app.derivatives.alignment import (
    COMPONENTS,
    CONTRACT_VERSION,
    HORIZONS,
    OVERVIEW_KEYS,
    map_timeframe,
)
from app.derivatives.models import LiquidatedSide
from app.derivatives.repository import DerivativesRepository
from app.main import app
from app.market_data.repository import CandleRepository
from tests.test_derivatives_horizon_api import (
    SYM,
    H,
    M,
    T,
    coverage,
    liquidation,
    ls_bar,
    oi_bar,
    settled,
)
from tests.test_derivatives_price_oi_api import candle

PATH = f"/derivatives/overview/okx/{SYM}"
SINGLE = {"funding": f"/derivatives/funding/okx/{SYM}/changes",
          "open_interest": f"/derivatives/open-interest/okx/{SYM}/changes",
          "long_short": f"/derivatives/long-short/okx/{SYM}/changes",
          "liquidations": f"/derivatives/liquidations/okx/{SYM}/windows",
          "price": f"/derivatives/price-oi/okx/{SYM}/changes"}


@pytest.fixture
def client(engine, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None))
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.repo, c.candles = DerivativesRepository(engine), CandleRepository(engine)
    yield c
    app.dependency_overrides.clear()


def iso(t):
    return t.isoformat()


def seed_everything(client):
    client.repo.save([oi_bar(T - H * (24 - i), str(1000 + i)) for i in range(25)])
    client.candles.save_candles([candle(T - H * (24 - i), str(60000 + 10 * i)) for i in range(25)])
    client.repo.save([ls_bar(T - H * (24 - i), str(1 + i)) for i in range(25)])
    ft = T - 2 * H
    client.repo.save([settled(ft - 8 * H * k, f"0.000{k + 1}") for k in range(6)])  # exact decimal strings
    client.repo.save([liquidation(T - 10 * M, LiquidatedSide.LONG, "3", "60000"),
                      liquidation(T - 2 * H, LiquidatedSide.SHORT, "1", "61000")])
    client.repo.save_coverage(coverage(T - 30 * H, T))


def single(client, name, **params):
    """What the component's own endpoint returns for the same as_of and parameters."""
    r = client.get(SINGLE[name], params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ aggregation and contract


def test_overview_follows_the_7_5_a_contract_and_equals_every_component_endpoint(client):
    seed_everything(client)
    r = client.get(PATH, params={"as_of": iso(T)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert list(body) == list(OVERVIEW_KEYS) and body["contract_version"] == CONTRACT_VERSION
    assert (body["exchange"], body["symbol"], body["as_of"]) == ("okx", SYM, iso(T))
    assert list(body["components"]) == list(COMPONENTS)  # fixed order
    assert body["price_alignment"] == map_timeframe("1H").as_dict() and body["horizons"] == HORIZONS
    params = {"funding": {"kind": "settled"}, "open_interest": {"timeframe": "1H", "unit": "coin"},
              "long_short": {"dataset": "accounts", "timeframe": "1H"}, "liquidations": {},
              "price": {"timeframe": "1H", "unit": "coin"}}
    for name, c in body["components"].items():
        assert c["outcome"] == "available" and c["error"] is None and c["parameters"] == params[name]
        assert c["analytics"] == single(client, name, as_of=iso(T))  # unchanged, nothing recomputed
        assert c["horizon_statuses"] == {h: x["status"] for h, x in c["analytics"]["results"].items()}
    statuses = {name: c["horizon_statuses"] for name, c in body["components"].items()}
    assert statuses["open_interest"] == statuses["price"] == statuses["long_short"] == {"1h": "OK", "4h": "OK", "24h": "OK"}
    assert statuses["funding"] == {"1h": "UNSUPPORTED", "4h": "UNSUPPORTED", "24h": "OK"}  # 8 h funding
    assert body["data_quality"] == {"components_available": 5, "components_with_errors": [],
                                    "non_ok_statuses": {"funding": ["UNSUPPORTED"]}}
    assert "Not a signal" in body["meaning"] and len(body["limitations"]) == 4


def test_non_default_parameters_reach_their_components(client):
    r = client.get(PATH, params={"as_of": iso(T), "timeframe": "4H", "unit": "usd", "long_short_dataset": "top_positions",
                                 "funding_kind": "estimate"})
    comps = r.json()["components"]
    assert comps["open_interest"]["analytics"] == single(client, "open_interest", as_of=iso(T), timeframe="4H", unit="usd")
    assert comps["price"]["analytics"] == single(client, "price", as_of=iso(T), timeframe="4H", unit="usd")
    assert comps["long_short"]["analytics"] == single(client, "long_short", as_of=iso(T), timeframe="4H",
                                                      dataset="top_positions")
    assert comps["funding"]["analytics"] == single(client, "funding", as_of=iso(T), kind="estimate")
    assert comps["funding"]["parameters"] == {"kind": "estimate"} and r.json()["price_alignment"]["candle_timeframe"] == "4h"


def test_one_shared_as_of_for_every_component(client):
    body = client.get(PATH).json()  # as_of omitted: resolved ONCE, then used everywhere
    stamps = {c["analytics"]["as_of"] for c in body["components"].values()}
    assert stamps == {body["as_of"]}
    seed_everything(client)
    earlier = client.get(PATH, params={"as_of": iso(T - 3 * H)}).json()
    assert {c["analytics"]["as_of"] for c in earlier["components"].values()} == {iso(T - 3 * H)}


def test_rows_after_as_of_never_change_the_overview(client):
    seed_everything(client)
    before = client.get(PATH, params={"as_of": iso(T)}).json()
    for record in (oi_bar(T + H, "9999"), ls_bar(T + H, "9"), settled(T + 6 * H, "0.009"),
                   liquidation(T - 5 * M, LiquidatedSide.LONG, "7", "60000", received=T + M)):  # each known only later
        client.repo.save([record])  # one dataset per save
    client.candles.save_candles([candle(T + H, "99999")])
    assert client.get(PATH, params={"as_of": iso(T)}).json() == before


def test_unaligned_period_keeps_each_component_semantics(client):
    body = client.get(PATH, params={"timeframe": "1D", "as_of": iso(T)}).json()
    assert body["price_alignment"]["state"] == "UNALIGNED" and "UTC+8" in body["price_alignment"]["reason"]
    assert set(body["components"]["price"]["horizon_statuses"].values()) == {"UNALIGNED"}
    assert set(body["components"]["open_interest"]["horizon_statuses"].values()) <= {"NO_DATA", "UNSUPPORTED"}
    assert body["components"]["price"]["outcome"] == "available"  # a status, not an error


def test_identical_requests_give_identical_output(client):
    seed_everything(client)
    a, b = client.get(PATH, params={"as_of": iso(T)}), client.get(PATH, params={"as_of": iso(T)})
    assert a.content == b.content


# ------------------------------------------------------------------ component failures are isolated


def test_a_failing_component_is_reported_and_does_not_affect_the_others(client, monkeypatch):
    seed_everything(client)

    def broken(*args, **kwargs):
        raise OperationalError("SELECT", {}, Exception("table gone"))

    def invalid(*args, **kwargs):
        raise ValueError("mixed long/short series: symbol has several values")

    monkeypatch.setattr(hv, "funding_changes_view", broken)
    monkeypatch.setattr(hv, "long_short_changes_view", invalid)
    r = client.get(PATH, params={"as_of": iso(T)})
    assert r.status_code == 200
    comps = r.json()["components"]
    assert comps["funding"]["outcome"] == "error" and comps["funding"]["analytics"] is None
    assert comps["funding"]["error"]["category"] == "database_error" and comps["funding"]["error"]["status_code"] == 503
    assert comps["long_short"]["error"] == {"status_code": 422, "category": "invalid_parameter",
                                            "message": "mixed long/short series: symbol has several values"}
    for name in ("open_interest", "liquidations", "price"):
        assert comps[name]["outcome"] == "available" and comps[name]["analytics"] == single(client, name, as_of=iso(T))
    dq = r.json()["data_quality"]
    assert dq["components_available"] == 3 and dq["components_with_errors"] == ["funding", "long_short"]


def test_a_real_database_failure_in_one_component_leaves_the_others_intact(client, engine):
    """Each component reads in its own session: a query that really fails (the funding table is gone; funding is
    read FIRST) leaves no aborted transaction behind for the components read after it (PostgreSQL)."""
    seed_everything(client)
    Base.metadata.tables["derivative_funding_rates"].drop(engine)
    r = client.get(PATH, params={"as_of": iso(T)})
    assert r.status_code == 200
    comps = r.json()["components"]
    assert comps["funding"]["outcome"] == "error" and comps["funding"]["error"]["category"] == "database_error"
    for name in ("open_interest", "long_short", "liquidations", "price"):
        assert comps[name]["outcome"] == "available" and comps[name]["analytics"] == single(client, name, as_of=iso(T))
    assert r.json()["data_quality"]["components_with_errors"] == ["funding"]


def test_a_configuration_error_stays_inside_its_component(client, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None, derivatives_freshness_funding_seconds=3600))
    body = client.get(PATH, params={"as_of": iso(T), "funding_kind": "estimate"}).json()
    assert body["components"]["funding"]["error"]["category"] == "invalid_configuration"
    assert body["components"]["funding"]["error"]["status_code"] == 500
    assert all(body["components"][n]["outcome"] == "available" for n in ("open_interest", "long_short", "liquidations", "price"))


def test_missing_tables_give_per_component_errors_and_no_database_gives_503(monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None))
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        app.dependency_overrides[get_engine] = lambda: bare
        r = TestClient(app).get(PATH, params={"as_of": iso(T)})
        assert r.status_code == 200
        comps = r.json()["components"]
        assert all(c["outcome"] == "error" and c["error"]["category"] == "database_error" for c in comps.values())
        assert r.json()["data_quality"]["components_available"] == 0
        app.dependency_overrides[get_engine] = lambda: None
        r = TestClient(app).get(PATH, params={"as_of": iso(T)})
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
    finally:
        app.dependency_overrides.clear()
        bare.dispose()


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize("params,category", [
    ({"timeframe": "snapshot"}, "invalid_timeframe"), ({"timeframe": "1h"}, "invalid_timeframe"),
    ({"as_of": "2026-11-28T10:00:00"}, "invalid_as_of"), ({"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"),
])
def test_invalid_parameters(client, params, category):
    r = client.get(PATH, params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


@pytest.mark.parametrize("params", [{"unit": "lots"}, {"long_short_dataset": "currency_accounts"},
                                    {"funding_kind": "predicted"}])
def test_invalid_enum_values(client, params):
    assert client.get(PATH, params=params).status_code == 422


def test_invalid_path_and_methods(client):
    r = client.get("/derivatives/overview/okx/BTC")
    assert r.status_code == 422 and r.json()["error"]["category"] == "invalid_symbol"
    assert client.get("/derivatives/overview/binance_usdm/BTCUSDT").status_code == 422
    assert client.post(PATH).status_code == 405


def test_the_overview_carries_no_score_or_signal():
    body_text = json.dumps(hv.OVERVIEW_MEANING + hv.OVERVIEW_NOTE + hv.COMPONENT_STATUS_NOTE).lower()
    assert "no combined score, direction or recommendation" in body_text and "not a signal" in body_text
    assert timedelta(seconds=max(HORIZONS.values())) == hv.LARGEST_HORIZON
