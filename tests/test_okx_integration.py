"""OKX through the service, repository and API; and Binance + OKX side by side.

Synthetic data only (source label ``synthetic_test_fixture``); no network.
"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import get_engine
from app.main import app
from app.market_data.api import get_adapter, resolve_exchange
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import ConnectivityReport
from app.market_data.repository import CandleRepository
from app.market_data.service import MarketDataService
from app.market_data.timeframes import Timeframe
from tests.market_helpers import NOW, FakeAdapter, contract, synthetic_candle

TF = Timeframe.H1


class BackwardFake(FakeAdapter):
    """Synthetic adapter that, like OKX, returns the NEWEST `limit` candles of a range."""

    name = "okx"
    pagination = "backward"

    def fetch_candles(self, symbol, timeframe, *, start_time=None, end_time=None, limit=500):
        self.calls.append({"symbol": symbol, "tf": timeframe, "start": start_time, "end": end_time})
        if isinstance(self.fail_on, ExchangeError):
            raise self.fail_on
        out, t = [], timeframe.floor(end_time or self.now)
        while start_time is None or t >= start_time:
            if len(out) >= limit or t < (self.listed_since or datetime(2000, 1, 1, tzinfo=UTC)):
                break
            if t not in self.holes and t <= timeframe.floor(self.now):
                out.append(synthetic_candle(symbol, timeframe, t, now=self.now, exchange="okx"))
            t -= timeframe.delta
        return sorted(out, key=lambda c: c.open_time)


def times(repo, exchange, symbol):
    return [c.open_time for c in repo.get_candles(exchange, symbol, TF, limit=10_000)]


def test_service_backward_pagination_stores_full_range_without_duplicates(engine):
    adapter = BackwardFake([contract("BTC-USDT-SWAP")])
    repo = CandleRepository(engine)
    service = MarketDataService(adapter, repo, page_size=10, clock=lambda: NOW)
    report = service.sync_series("BTC-USDT-SWAP", TF, lookback_days=1)
    stored = times(repo, "okx", "BTC-USDT-SWAP")
    assert len(stored) == len(set(stored)) == 24 and stored == sorted(stored)
    assert report.inserted == 24 and report.requests == 3 and report.remaining_gaps == 0
    # the first request asks for the end of the window; each later one moves the end back
    ends = [c["end"] for c in adapter.calls]
    assert ends == sorted(ends, reverse=True) and len(set(ends)) == 3


def test_service_backward_incremental_gap_and_provisional(engine):
    hole = [datetime(2026, 1, 15, h, tzinfo=UTC) for h in (5, 6)]
    adapter = BackwardFake([contract("BTC-USDT-SWAP")], holes=hole)
    repo = CandleRepository(engine)
    service = MarketDataService(adapter, repo, page_size=7, clock=lambda: NOW)
    first = service.sync_series("BTC-USDT-SWAP", TF, lookback_days=1)
    assert first.remaining_gaps == 2
    adapter.holes.clear()
    second = service.sync_series("BTC-USDT-SWAP", TF, lookback_days=1)
    assert second.inserted == 2 and second.remaining_gaps == 0
    assert TF.floor(NOW) not in times(repo, "okx", "BTC-USDT-SWAP")  # forming candle not stored as final


def test_same_symbol_and_time_do_not_collide_across_exchanges(engine):
    repo = CandleRepository(engine)
    t0 = datetime(2026, 1, 15, 6, tzinfo=UTC)
    a = synthetic_candle("BTCUSDT", TF, t0, exchange="binance_usdm")
    b = replace(a, exchange="okx")  # identical symbol, timeframe and open_time
    assert repo.save_candles([a]).inserted == 1
    assert repo.save_candles([b]).inserted == 1  # not treated as a duplicate
    assert repo.save_candles([a, b]).skipped_duplicates == 2
    assert len(repo.get_candles("binance_usdm", "BTCUSDT", TF)) == 1
    assert len(repo.get_candles("okx", "BTCUSDT", TF)) == 1


# --------------------------------------------------------------------- API


@pytest.fixture
def both(engine, monkeypatch):
    adapters = {
        "binance_usdm": FakeAdapter([contract("BTCUSDT"), contract("ETHUSDT")]),
        "okx": FakeAdapter([contract("BTC-USDT-SWAP"), contract("AAPL-USDT-SWAP", asset_class="equity")]),
    }
    monkeypatch.setattr(get_settings(), "okx_symbols", ["BTC-USDT-SWAP", "AAPL-USDT-SWAP", "GONE-USDT-SWAP"])
    monkeypatch.setattr(get_settings(), "market_symbols", ["BTCUSDT", "ETHUSDT"])

    def pick(exchange: str = Depends(resolve_exchange)):
        return adapters[exchange]

    app.dependency_overrides[get_adapter] = pick
    app.dependency_overrides[get_engine] = lambda: engine
    yield TestClient(app), adapters, engine
    app.dependency_overrides.clear()


def seed(engine, exchange, symbol, n):
    t0 = datetime(2026, 1, 15, 6, tzinfo=UTC)
    CandleRepository(engine).save_candles(
        [synthetic_candle(symbol, TF, t0 + TF.delta * i, exchange=exchange) for i in range(n)]
    )


def test_status_selects_exchange_and_defaults_to_binance(both):
    client, adapters, _ = both
    adapters["okx"].check_connectivity = lambda: ConnectivityReport(
        ok=False, exchange="okx", failure_category=FailureCategory.REGIONAL_RESTRICTION
    )
    okx = client.get("/market/status", params={"exchange": "okx"}).json()
    assert okx["exchange"] == "okx" and okx["status"] == "unavailable"
    assert okx["failure_category"] == "regional_restriction"
    default = client.get("/market/status").json()  # backwards compatible: no parameter
    assert default["status"] == "ok" and default["exchange"] == "fake_test_exchange"


def test_symbols_use_the_exchange_specific_list(both):
    client, _, _ = both
    okx = client.get("/market/symbols", params={"exchange": "okx"}).json()
    assert okx["selected"] == ["BTC-USDT-SWAP"] and okx["requested"] == 3
    assert okx["unavailable"] == {
        "AAPL-USDT-SWAP": "not_crypto(asset_class=equity)",
        "GONE-USDT-SWAP": "not_listed",
    }
    default = client.get("/market/symbols").json()
    assert default["selected"] == ["BTCUSDT", "ETHUSDT"]


def test_candles_are_isolated_per_exchange(both):
    client, _, engine = both
    seed(engine, "binance_usdm", "BTCUSDT", 4)
    seed(engine, "okx", "BTC-USDT-SWAP", 2)
    okx = client.get("/market/candles", params={"exchange": "okx", "symbol": "BTC-USDT-SWAP", "timeframe": "1h"}).json()
    binance = client.get("/market/candles", params={"symbol": "BTCUSDT", "timeframe": "1h"}).json()
    assert (okx["exchange"], okx["count"]) == ("okx", 2)
    assert (binance["exchange"], binance["count"]) == ("binance_usdm", 4)
    # a Binance symbol requested from OKX (and vice versa) returns nothing, not the other exchange's data
    assert client.get("/market/candles", params={"exchange": "okx", "symbol": "BTCUSDT", "timeframe": "1h"}).json()["count"] == 0
    assert client.get("/market/candles", params={"symbol": "BTC-USDT-SWAP", "timeframe": "1h"}).json()["count"] == 0


def test_candle_numbers_have_no_padding_zeros(both):
    client, _, engine = both
    seed(engine, "okx", "BTC-USDT-SWAP", 1)
    c = client.get("/market/candles", params={"exchange": "okx", "symbol": "BTC-USDT-SWAP", "timeframe": "1h"}).json()["candles"][0]
    assert c["volume"] == "10.5" and c["open"].count("0") <= 3 and not c["open"].endswith("0000")


@pytest.mark.parametrize("params", [{"exchange": "kraken"}, {"exchange": ""}])
def test_unknown_exchange_is_rejected(both, params):
    client, _, _ = both
    assert client.get("/market/status", params=params).status_code == 422
    assert client.get("/market/candles", params={**params, "symbol": "BTCUSDT", "timeframe": "1h"}).status_code == 422


def test_symbol_validation_allows_okx_ids_but_not_injection(both):
    client, _, _ = both
    ok = client.get("/market/candles", params={"exchange": "okx", "symbol": "btc-usdt-swap", "timeframe": "1h"})
    assert ok.status_code == 200 and ok.json()["symbol"] == "BTC-USDT-SWAP"
    assert client.get("/market/candles", params={"symbol": "BTC;DROP", "timeframe": "1h"}).status_code == 422


def test_both_exchanges_sync_into_one_database_side_by_side(engine):
    repo = CandleRepository(engine)
    for adapter, symbol in (
        (FakeAdapter([contract("BTCUSDT")]), "BTCUSDT"),
        (BackwardFake([contract("BTC-USDT-SWAP")]), "BTC-USDT-SWAP"),
    ):
        report = MarketDataService(adapter, repo, page_size=10, clock=lambda: NOW).sync_all(
            [symbol], [TF], {"1h": 1}
        )
        assert report.ok
    assert len(repo.get_candles("fake_test_exchange", "BTCUSDT", TF)) == 24
    assert len(repo.get_candles("okx", "BTC-USDT-SWAP", TF)) == 24
