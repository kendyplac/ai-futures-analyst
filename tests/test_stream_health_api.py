"""Health evaluation, status/latest API and CLI. Synthetic snapshots; no network."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config.settings import Settings
from app.database import get_engine
from app.main import app
from app.market_data.stream import __main__ as cli
from app.market_data.stream.snapshots import SnapshotRepository
from app.market_data.stream.state import evaluate_health, iso

NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
KW = dict(stale_after_seconds=30.0, snapshot_ttl_seconds=10.0)


def payload(*, ticker_age=1.0, candle_age=1.0, up=(True, True), state="running", requested=4, active=4,
            channels=("tickers", "candles"), reconnects=0, error=None):
    ago = lambda s: None if s is None else iso(NOW - timedelta(seconds=s))  # noqa: E731
    conns = {}
    for name, ok in zip(("public", "business"), up):
        conns[name] = {"host": "ws.okx.com", "connected": ok, "connected_since": ago(120) if ok else None,
                       "reconnects": reconnects, "last_error": error, "last_error_at": ago(5) if error else None,
                       "last_message_at": ago(1), "messages": 10}
    return {
        "exchange": "okx", "state": state, "started_at": ago(300), "snapshot_at": iso(NOW), "channels": list(channels),
        "timeframes": ["1m"], "connections": conns,
        "subscriptions": {"requested": requested, "active": active, "failed": {}},
        "instruments": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"], "unavailable_instruments": {},
        "last_message_at": ago(min(x for x in (ticker_age, candle_age) if x is not None) if (ticker_age, candle_age) != (None, None) else None),
        "last_data_at": ago(min(x for x in (ticker_age, candle_age) if x is not None) if (ticker_age, candle_age) != (None, None) else None),
        "last_ticker_at": ago(ticker_age), "last_candle_message_at": ago(candle_age),
        "last_confirmed_candle": {"symbol": "BTC-USDT-SWAP", "timeframe": "1m", "open_time": ago(60)},
        "last_disconnect": None, "recovery": {"pending": 0, "runs": 0},
        "counters": {"messages": 10}, "tickers": {}, "open_candles": {},
    }


def health(p, updated_age=1.0):
    return evaluate_health(p, None if p is None else NOW - timedelta(seconds=updated_age), NOW, **KW)


def test_healthy_only_when_connected_subscribed_and_data_fresh():
    h = health(payload())
    assert h["health"] == "healthy" and h["reasons"] == []
    assert h["uptime_seconds"] == 120 and h["data_age_seconds"] == 1.0


def test_connected_but_silent_stream_is_stale_not_healthy():
    assert health(payload(ticker_age=45))["health"] == "stale"
    assert health(payload(candle_age=45))["health"] == "stale"
    assert "ticker" in health(payload(ticker_age=45))["reasons"][0]
    assert health(payload(ticker_age=None, candle_age=None))["health"] == "stale"  # connected, nothing ever arrived


def test_stale_threshold_boundary():
    assert health(payload(ticker_age=29))["health"] == "healthy"
    assert health(payload(ticker_age=31))["health"] == "stale"


def test_connection_problems_are_not_healthy():
    assert health(payload(up=(True, False)))["health"] == "degraded"
    assert health(payload(up=(False, False)))["health"] == "disconnected"
    assert health(payload(active=2))["health"] == "degraded"


def test_dead_process_is_reported_down_even_if_the_snapshot_says_running():
    h = health(payload(), updated_age=120)
    assert h["health"] == "down" and "not updated" in h["reasons"][0]


def test_other_states():
    assert health(None)["health"] == "not_running"
    assert health(payload(state="stopped"))["health"] == "stopped"
    assert health(payload(state="standby"))["health"] == "standby"
    assert health(payload(state="stopping"))["health"] == "stopping"


def test_ticker_only_stream_does_not_expect_candles():
    assert health(payload(channels=("tickers",), candle_age=None))["health"] == "healthy"
    assert health(payload(channels=("candles",), ticker_age=None))["health"] == "healthy"


# ---- API

@pytest.fixture
def client(engine):
    app.dependency_overrides[get_engine] = lambda: engine
    yield TestClient(app), SnapshotRepository(engine)
    app.dependency_overrides.clear()


def seed(repo, p=None, age=0.0):
    now = datetime.now(UTC)
    p = p or payload()
    # re-base all timestamps in the synthetic payload onto the real clock
    shift = now - NOW
    text = json.dumps(p)
    def rebase(obj):
        if isinstance(obj, dict):
            return {k: rebase(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [rebase(v) for v in obj]
        if isinstance(obj, str) and obj.endswith("Z") and obj[:4] == "2026":
            return iso(datetime.fromisoformat(obj.replace("Z", "+00:00")) + shift)
        return obj
    repo.save("okx", rebase(json.loads(text)), now - timedelta(seconds=age))


def test_status_when_no_stream_ever_ran(client):
    c, _ = client
    body = c.get("/market/stream/status").json()
    assert body["health"] == "not_running" and body["exchange"] == "okx" and "enabled" in body


def test_status_reports_health_connections_and_counters(client):
    c, repo = client
    seed(repo, payload(reconnects=2, error="connection_closed(code=1006)"))
    body = c.get("/market/stream/status").json()
    assert body["health"] == "healthy" and body["state"] == "running"
    assert body["monitored_instruments"] == 2 and body["reconnect_count"] == 4  # 2 per connection
    assert body["subscriptions"] == {"requested": 4, "active": 4, "failed": {}}
    assert body["last_error"] == "connection_closed(code=1006)"
    assert body["last_confirmed_candle"]["symbol"] == "BTC-USDT-SWAP"
    assert body["connections"]["public"]["host"] == "ws.okx.com" and body["uptime_seconds"] > 100
    assert body["data_age_seconds"] < 5 and body["last_ticker_at"] and body["last_message_at"]


def test_status_flags_stale_and_down(client):
    c, repo = client
    seed(repo, payload(ticker_age=90))
    assert c.get("/market/stream/status").json()["health"] == "stale"
    seed(repo, payload(), age=300)  # snapshot not refreshed for 5 minutes
    assert c.get("/market/stream/status").json()["health"] == "down"


def test_status_never_contains_secrets(client):
    c, repo = client
    seed(repo)
    text = c.get("/market/stream/status").text.lower()
    assert all(w not in text for w in ("password", "token", "secret", "apikey", "postgresql"))


def test_latest_returns_tickers_and_open_candles_with_age(client):
    c, repo = client
    p = payload()
    stamp = iso(NOW - timedelta(seconds=2))
    p["tickers"] = {s: {"last": "100", "volume_24h_base": "5", "exchange_ts": stamp, "received_at": stamp} for s in ("BTC-USDT-SWAP", "ETH-USDT-SWAP")}
    p["open_candles"] = {"BTC-USDT-SWAP|1m": {"symbol": "BTC-USDT-SWAP", "timeframe": "1m", "open_time": stamp, "open": "1", "high": "2", "low": "1", "close": "2", "volume": "3", "is_final": False, "received_at": stamp}}
    seed(repo, p)
    body = c.get("/market/stream/latest").json()
    assert set(body["tickers"]) == {"BTC-USDT-SWAP", "ETH-USDT-SWAP"} and body["tickers"]["BTC-USDT-SWAP"]["age_seconds"] < 10
    assert len(body["open_candles"]) == 1 and body["open_candles"][0]["is_final"] is False
    only = c.get("/market/stream/latest", params={"symbol": "eth-usdt-swap"}).json()
    assert set(only["tickers"]) == {"ETH-USDT-SWAP"} and only["open_candles"] == []


@pytest.mark.parametrize("params", [{"exchange": "binance_usdm"}, {"exchange": "kraken"}, {"symbol": "BTC;DROP"}])
def test_latest_validation(client, params):
    c, _ = client
    assert c.get("/market/stream/latest", params=params).status_code == 422
    if "symbol" not in params:
        assert c.get("/market/stream/status", params=params).status_code == 422


def test_endpoints_without_database_are_503(client):
    c, _ = client
    app.dependency_overrides[get_engine] = lambda: None
    for path in ("/market/stream/status", "/market/stream/latest"):
        r = c.get(path)
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"


# ---- CLI

def test_cli_status_and_latest_print_json(engine, monkeypatch, capsys):
    seed(SnapshotRepository(engine), payload())
    monkeypatch.setattr(cli, "get_engine", lambda: engine)
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["health"] == "healthy"
    assert cli.main(["latest", "--symbol", "BTC-USDT-SWAP"]) == 0
    assert json.loads(capsys.readouterr().out)["exchange"] == "okx"


def test_cli_without_database_exits_with_error(monkeypatch, capsys):
    monkeypatch.setattr(cli, "get_engine", lambda: None)
    assert cli.main(["status"]) == 2
    assert cli.main(["run"]) == 2
    assert "AFA_DATABASE_URL" in capsys.readouterr().err


# ---- settings

def test_stream_settings_defaults_are_safe():
    s = Settings(_env_file=None)
    assert s.stream_enabled is False and s.stream_embedded is False  # off unless explicitly enabled
    assert s.stream_symbol_list() == s.okx_symbols and s.stream_timeframes == ["1m"]
    assert s.stream_public_url.startswith("wss://ws.okx.com") and s.stream_business_url.endswith("/business")


def test_stream_settings_env_overrides(monkeypatch):
    monkeypatch.setenv("AFA_STREAM_ENABLED", "true")
    monkeypatch.setenv("AFA_STREAM_SYMBOLS", "btc-usdt-swap,eth-usdt-swap")
    monkeypatch.setenv("AFA_STREAM_TIMEFRAMES", "1m,5m")
    monkeypatch.setenv("AFA_STREAM_CHANNELS", "tickers")
    monkeypatch.setenv("AFA_STREAM_STALE_AFTER_SECONDS", "45")
    s = Settings(_env_file=None)
    assert s.stream_enabled and s.stream_symbol_list() == ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    assert s.stream_timeframes == ["1m", "5m"] and s.stream_channels == ["tickers"] and s.stream_stale_after_seconds == 45


@pytest.mark.parametrize("kwargs", [
    {"stream_timeframes": ["2m"]}, {"stream_channels": ["trades"]}, {"stream_channels": []},
    {"stream_heartbeat_seconds": 30}, {"stream_heartbeat_seconds": 0.5}, {"stream_public_url": "https://x"},
    {"stream_reconnect_base_seconds": 0}, {"stream_stale_after_seconds": -1}, {"stream_recovery_max_candles": 1501},
    {"stream_symbols": ["A-USDT-SWAP", "A-USDT-SWAP"]}, {"stream_exchange": "binance_usdm"},
])
def test_invalid_stream_settings_rejected(kwargs):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kwargs)
