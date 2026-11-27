from datetime import UTC, datetime

import pytest

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.repository import CandleRepository
from app.market_data.service import MarketDataService
from app.market_data.timeframes import Timeframe
from tests.market_helpers import FAKE_EXCHANGE, NOW, FakeAdapter, contract

TF = Timeframe.H1
# NOW = 2026-01-15 12:07:30 -> last closed 1h candle opens 11:00, current (provisional) 12:00.
LAST_CLOSED = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)


def make(engine, adapter=None, page_size=1000):
    adapter = adapter or FakeAdapter([contract("BTCUSDT"), contract("ETHUSDT")])
    repo = CandleRepository(engine)
    return adapter, repo, MarketDataService(adapter, repo, page_size=page_size, clock=lambda: NOW)


def stored_times(repo, symbol="BTCUSDT", provisional=False):
    return [
        r.open_time
        for r in repo.get_candles(FAKE_EXCHANGE, symbol, TF, limit=10_000, include_provisional=provisional)
    ]


def test_historical_download_paginates(engine):
    adapter, repo, service = make(engine, page_size=10)
    report = service.sync_series("BTCUSDT", TF, lookback_days=1)  # 24h window ending at 11:00
    times = stored_times(repo)
    assert len(times) == 24 and times[-1] == LAST_CLOSED
    assert report.requests == 3 and report.inserted == 24  # 10 + 10 + 4
    assert report.remaining_gaps == 0 and report.ok


def test_exact_multiple_of_page_size_terminates(engine):
    _, repo, service = make(engine, page_size=12)
    report = service.sync_series("BTCUSDT", TF, lookback_days=1)
    assert len(stored_times(repo)) == 24 and report.requests == 2  # no wasted empty request


def test_incomplete_candle_not_stored_as_final(engine):
    _, repo, service = make(engine)
    service.sync_series("BTCUSDT", TF, lookback_days=1)
    assert TF.floor(NOW) not in stored_times(repo, provisional=True)


def test_provisional_candle_stored_only_when_requested_and_flagged(engine):
    _, repo, service = make(engine)
    service.sync_series("BTCUSDT", TF, lookback_days=1, include_provisional=True)
    rows = repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF, limit=100, include_provisional=True)
    assert rows[-1].open_time == TF.floor(NOW) and rows[-1].is_final is False
    assert all(r.is_final for r in rows[:-1])


def test_second_run_fetches_only_new_candles_and_creates_no_duplicates(engine):
    adapter, repo, service = make(engine)
    service.sync_series("BTCUSDT", TF, lookback_days=1)
    adapter.calls.clear()
    report = service.sync_series("BTCUSDT", TF, lookback_days=1)
    assert report.inserted == 0 and report.fetched == 0 and adapter.calls == []
    # Time passes: two more candles close.
    adapter.now = datetime(2026, 1, 15, 14, 0, 5, tzinfo=UTC)
    service2 = MarketDataService(adapter, repo, clock=lambda: adapter.now)
    adapter.calls.clear()
    report = service2.sync_series("BTCUSDT", TF, lookback_days=1)
    assert report.inserted == 2 and report.fetched == 2  # only 12:00 and 13:00
    assert len(stored_times(repo)) == len(set(stored_times(repo)))


def test_missing_intervals_are_detected_and_filled(engine):
    hole = [datetime(2026, 1, 15, h, 0, tzinfo=UTC) for h in (5, 6)]
    adapter, repo, service = make(engine, FakeAdapter([contract("BTCUSDT")], holes=hole))
    first = service.sync_series("BTCUSDT", TF, lookback_days=1)
    assert first.remaining_gaps == 2  # exchange genuinely lacks them: reported, not invented
    assert not any(t in stored_times(repo) for t in hole)
    adapter.holes.clear()  # data becomes available later
    second = service.sync_series("BTCUSDT", TF, lookback_days=1)
    assert second.inserted == 2 and second.remaining_gaps == 0
    assert all(t in stored_times(repo) for t in hole)


def test_head_backfill_when_lookback_grows(engine):
    _, repo, service = make(engine)
    service.sync_series("BTCUSDT", TF, lookback_days=1)
    report = service.sync_series("BTCUSDT", TF, lookback_days=2)
    assert report.inserted == 24 and len(stored_times(repo)) == 48


def test_symbol_listed_later_has_no_phantom_candles(engine):
    listed = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    _, repo, service = make(engine, FakeAdapter([contract("BTCUSDT")], listed_since=listed))
    report = service.sync_series("BTCUSDT", TF, lookback_days=3)
    assert stored_times(repo)[0] == listed and report.remaining_gaps == 0


def test_sync_all_multiple_symbols_timeframes_and_unavailable_symbols(engine):
    adapter, repo, service = make(engine)
    progress = []
    report = service.sync_all(
        ["BTCUSDT", "ETHUSDT", "GONEUSDT"],
        [Timeframe.H1, Timeframe.H4],
        {"1h": 1, "4h": 2},
        progress=lambda done, total, s: progress.append((done, total)),
    )
    assert report.selected == ["BTCUSDT", "ETHUSDT"] and report.unavailable == {"GONEUSDT": "not_listed"}
    assert len(report.series) == 4 and report.ok
    assert progress == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert not any(c["symbol"] == "GONEUSDT" for c in adapter.calls)
    assert repo.get_candles(FAKE_EXCHANGE, "ETHUSDT", Timeframe.H4, limit=100)


def test_per_series_failure_is_isolated(engine):
    class Flaky(FakeAdapter):
        def fetch_candles(self, symbol, *a, **kw):
            if symbol == "ETHUSDT":
                raise ExchangeError(FailureCategory.TIMEOUT)
            return super().fetch_candles(symbol, *a, **kw)

    _, repo, service = make(engine, Flaky([contract("BTCUSDT"), contract("ETHUSDT")]))
    report = service.sync_all(["BTCUSDT", "ETHUSDT"], [TF], {"1h": 1})
    by_symbol = {s.symbol: s for s in report.series}
    assert by_symbol["BTCUSDT"].ok and by_symbol["ETHUSDT"].error_category == "timeout"
    assert not report.ok and report.aborted_reason is None
    assert len(stored_times(repo)) == 24


def test_regional_restriction_aborts_the_run_and_stores_nothing(engine):
    adapter = FakeAdapter(
        [contract("BTCUSDT"), contract("ETHUSDT")], fail_on=None
    )
    original = adapter.fetch_candles

    def blocked(*a, **kw):
        raise ExchangeError(FailureCategory.REGIONAL_RESTRICTION, http_status=451)

    adapter.fetch_candles = blocked
    _, repo, service = make(engine, adapter)
    report = service.sync_all(["BTCUSDT", "ETHUSDT"], [TF, Timeframe.H4], {"1h": 1, "4h": 1})
    assert report.aborted_reason == "regional_restriction" and not report.ok
    assert len(report.series) == 1  # stopped immediately, did not hammer the exchange
    assert stored_times(repo) == []
    adapter.fetch_candles = original


def test_unreachable_exchange_during_universe_resolution(engine):
    adapter = FakeAdapter(fail_on=ExchangeError(FailureCategory.REGIONAL_RESTRICTION))
    _, _, service = make(engine, adapter)
    report = service.sync_all(["BTCUSDT"], [TF], {"1h": 1})
    assert report.aborted_reason == "regional_restriction" and report.series == []


def test_pagination_that_does_not_advance_fails_loudly(engine):
    class Stuck(FakeAdapter):
        def fetch_candles(self, symbol, timeframe, *, start_time=None, **kw):
            from tests.market_helpers import synthetic_candle

            return [synthetic_candle(symbol, timeframe, start_time - timeframe.delta * 2)] * 3

    _, _, service = make(engine, Stuck([contract("BTCUSDT")]), page_size=3)
    with pytest.raises(ExchangeError):
        service.sync_series("BTCUSDT", TF, lookback_days=1)
