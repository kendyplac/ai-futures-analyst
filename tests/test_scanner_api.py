"""Scanner API endpoints with a fake exchange and a real database (synthetic data)."""

import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.scanner.api import get_scanner
from app.scanner.service import ScannerService
from tests.scanner_helpers import H1, INVALID_CONTRACTS, NOW, ScanAdapter, c, make_settings, seed, trend_closes

UP = "UPP-USDT-SWAP"


@pytest.fixture
def api(stream_engine, monkeypatch):
    seed(stream_engine, UP, trend_closes(700, 2.0), H1)
    s = make_settings(scanner_timeframes=["1h"])
    import app.scanner.api as scanner_api

    monkeypatch.setattr(scanner_api, "get_settings", lambda: s)
    svc = ScannerService(settings=s, engine=stream_engine, adapter=ScanAdapter([c(UP), c("NOD-USDT-SWAP")] + INVALID_CONTRACTS,
                                                                               tickers={UP: (100.0, 50)}),
                         clock=lambda: NOW)
    app.dependency_overrides[get_scanner] = lambda: svc
    with TestClient(app) as client:
        yield client, svc
    app.dependency_overrides.clear()


def wait_idle(client, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        if client.get("/scanner/status").json()["status"] == "idle":
            return
        time.sleep(0.05)
    raise AssertionError("scan did not finish")


def test_universe_endpoint(api):
    client, _ = api
    body = client.get("/scanner/universe").json()
    assert body["eligible"] == 2 and body["total_listed"] == 10
    assert {i["symbol"] for i in body["instruments"]} == {UP, "NOD-USDT-SWAP"}
    assert body["excluded_instruments"]["AAPL-USDT-SWAP"] == "not_crypto(asset_class=equity)"
    up = next(i for i in body["instruments"] if i["symbol"] == UP)
    assert up["quote_volume_24h"] == 5000.0


def test_results_before_any_scan_is_404(api):
    client, _ = api
    r = client.get("/scanner/results")
    assert r.status_code == 404 and r.json()["error"]["category"] == "no_scan_results"


def test_run_status_results_and_per_instrument(api):
    client, _ = api
    r = client.post("/scanner/run", json={"max_symbols": 10})
    assert r.status_code == 202 and r.json()["status"] == "running"
    wait_idle(client)
    st = client.get("/scanner/status").json()
    assert st["latest_run"]["status"] == "completed" and st["latest_run"]["progress"]["done"] == 2
    res = client.get("/scanner/results").json()
    assert res["count"] == 1 and res["results"][0]["instrument"] == UP and res["results"][0]["rank"] == 1
    assert res["summary"]["instruments_eligible"] == 2 and "components" in res["results"][0]["ranking"]
    allr = client.get("/scanner/results", params={"status": "ALL"}).json()
    assert {r_["status"] for r_ in allr["results"]} == {"CANDIDATE", "EXCLUDED"}
    one = client.get(f"/scanner/results/okx/{UP.lower()}").json()
    assert one["result"]["instrument"] == UP and one["result"]["score"] > 0
    assert client.get("/scanner/results/okx/ZZZ-USDT-SWAP").status_code == 404
    assert client.get(f"/scanner/results/binance_usdm/{UP}").status_code == 404
    first_cond = res["results"][0]["conditions"][0]["condition"]
    assert client.get("/scanner/results", params={"condition": first_cond}).json()["count"] == 1


def test_run_while_running_is_409_and_cooldown_is_429(api, monkeypatch):
    client, svc = api
    import app.scanner.api as scanner_api
    from tests.scanner_helpers import make_settings as ms

    svc._s = ms(scanner_timeframes=["1h"], scanner_min_run_interval_seconds=600)
    orig = svc._analyse_instrument
    svc._analyse_instrument = lambda *a: (time.sleep(0.3), orig(*a))[1]
    assert client.post("/scanner/run").status_code == 202
    svc._last_manual_start = -1e18  # bypass cooldown to reach the busy check
    r = client.post("/scanner/run")
    assert r.status_code == 409 and r.json()["error"]["category"] == "scan_running"
    wait_idle(client)
    svc._last_manual_start = time.monotonic()
    r = client.post("/scanner/run")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 500
    assert scanner_api  # module used for monkeypatching in the fixture


def test_cancel(api):
    client, svc = api
    assert client.post("/scanner/cancel").status_code == 409
    orig = svc._analyse_instrument
    svc._analyse_instrument = lambda *a: (time.sleep(0.4), orig(*a))[1]
    assert client.post("/scanner/run", json={"fill_missing": False}).status_code == 202
    time.sleep(0.1)
    assert client.post("/scanner/cancel").status_code == 202
    wait_idle(client)
    assert client.get("/scanner/status").json()["latest_run"]["status"] == "cancelled"


@pytest.mark.parametrize("body", [
    {"timeframes": ["2m"]}, {"max_symbols": 0}, {"max_symbols": 10000}, {"bogus": 1},
    {"allowed_conditions": ["BUY"]}, {"primary_timeframe": "4h"}, {"min_quote_volume_24h": -5},
])
def test_run_validation(api, body):
    client, _ = api
    r = client.post("/scanner/run", json=body)
    assert r.status_code == 422, r.text


def test_results_validation(api):
    client, _ = api
    assert client.get("/scanner/results", params={"condition": "BUY_SIGNAL"}).status_code == 422
    assert client.get("/scanner/results", params={"limit": 0}).status_code == 422
    assert client.get("/scanner/results", params={"status": "WINNERS"}).status_code == 422


def test_no_database_is_503():
    app.dependency_overrides[get_scanner] = lambda: None
    try:
        c_ = TestClient(app)
        for method, path in (("get", "/scanner/universe"), ("get", "/scanner/status"), ("get", "/scanner/results"),
                             ("post", "/scanner/run"), ("post", "/scanner/cancel")):
            assert getattr(c_, method)(path).status_code == 503
    finally:
        app.dependency_overrides.clear()


def test_no_trading_vocabulary_in_results(api):
    import json

    client, _ = api
    client.post("/scanner/run")
    wait_idle(client)
    body = client.get("/scanner/results", params={"status": "ALL"}).json()
    text = json.dumps({k: v for k, v in body.items() if k != "summary"}).lower()
    assert all(w not in text for w in ('"buy"', '"sell"', "order", '"long"', '"short"', "take_profit", "stop_loss"))
