import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.main import app
from app.market_data.api import get_adapter
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import ConnectivityReport
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from tests.market_helpers import NOW, FakeAdapter, contract, synthetic_candle
from tests.test_market_repository import T0

EXCHANGE = "binance_usdm"  # what settings.market_exchange resolves to


@pytest.fixture
def client(engine):
    adapter = FakeAdapter([contract("BTCUSDT"), contract("ETHUSDT"), contract("OLDUSDT", status="BREAK")])
    app.dependency_overrides[get_adapter] = lambda: adapter
    app.dependency_overrides[get_engine] = lambda: engine
    yield TestClient(app), adapter, engine
    app.dependency_overrides.clear()


def seed(engine, n=5):
    repo = CandleRepository(engine)
    repo.save_candles(
        [
            synthetic_candle("BTCUSDT", Timeframe.H1, T0 + Timeframe.H1.delta * i, exchange=EXCHANGE)
            for i in range(n)
        ]
    )


def test_status_ok(client):
    c, adapter, _ = client
    body = c.get("/market/status").json()
    assert body["status"] == "ok" and body["failure_category"] is None
    assert body["data_source"] == "synthetic_test_fixture"


def test_status_reports_regional_restriction_without_pretending(client):
    c, adapter, _ = client
    adapter.check_connectivity = lambda: ConnectivityReport(
        ok=False, exchange="binance_usdm", failure_category=FailureCategory.REGIONAL_RESTRICTION
    )
    r = c.get("/market/status")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "unavailable" and body["failure_category"] == "regional_restriction"
    assert body["server_time"] is None


def test_symbols_reports_selected_and_unavailable(client, monkeypatch):
    c, _, _ = client
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "market_symbols", ["BTCUSDT", "OLDUSDT", "NOPEUSDT"])
    body = c.get("/market/symbols").json()
    assert body["selected"] == ["BTCUSDT"]
    assert body["unavailable"] == {"OLDUSDT": "not_trading(status=BREAK)", "NOPEUSDT": "not_listed"}
    assert body["requested"] == 3


def test_symbols_when_exchange_blocked_returns_503_with_generic_message(client):
    c, adapter, _ = client
    adapter.fail_on = ExchangeError(FailureCategory.REGIONAL_RESTRICTION, "secret internal detail", http_status=451)
    r = c.get("/market/symbols")
    assert r.status_code == 503
    assert r.json()["error"]["category"] == "regional_restriction"
    assert "secret" not in r.text and "Traceback" not in r.text


def test_candles_from_database(client):
    c, _, engine = client
    seed(engine)
    r = c.get("/market/candles", params={"symbol": "btcusdt", "timeframe": "1h", "limit": 3})
    assert r.status_code == 200
    body = r.json()
    assert (body["symbol"], body["timeframe"], body["count"]) == ("BTCUSDT", "1h", 3)
    first = body["candles"][0]
    assert first["open"].replace(".", "").isdigit() and isinstance(first["open"], str)
    assert first["open_time"].endswith("Z") or first["open_time"].endswith("+00:00")
    assert first["is_final"] is True and first["source"] == "synthetic_test_fixture"
    times = [x["open_time"] for x in body["candles"]]
    assert times == sorted(times)


def test_candles_empty_when_nothing_stored(client):
    c, _, _ = client
    body = c.get("/market/candles", params={"symbol": "BTCUSDT", "timeframe": "1d"}).json()
    assert body["count"] == 0 and body["candles"] == []


@pytest.mark.parametrize(
    "params",
    [
        {"symbol": "BTCUSDT", "timeframe": "2m"},
        {"symbol": "BTCUSDT", "timeframe": "1h", "limit": 0},
        {"symbol": "BTCUSDT", "timeframe": "1h", "limit": 1501},
        {"symbol": "BTC;DROP", "timeframe": "1h"},
        {"symbol": "B", "timeframe": "1h"},
        {"timeframe": "1h"},
        {"symbol": "BTCUSDT"},
    ],
)
def test_candles_parameter_validation(client, params):
    c, _, _ = client
    assert c.get("/market/candles", params=params).status_code == 422


def test_candles_without_database_is_503(client):
    c, _, _ = client
    app.dependency_overrides[get_engine] = lambda: None
    r = c.get("/market/candles", params={"symbol": "BTCUSDT", "timeframe": "1h"})
    assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
