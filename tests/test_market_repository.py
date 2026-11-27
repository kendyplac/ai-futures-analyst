from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from tests.market_helpers import FAKE_EXCHANGE, NOW, synthetic_candle

TF = Timeframe.H1
T0 = datetime(2026, 1, 15, 6, 0, tzinfo=UTC)  # final candles; NOW is 12:07


def candles(n, start=T0, symbol="BTCUSDT"):
    return [synthetic_candle(symbol, TF, start + TF.delta * i) for i in range(n)]


def test_persists_and_reads_back_in_utc(engine):
    repo = CandleRepository(engine)
    result = repo.save_candles(candles(3))
    assert (result.inserted, result.updated, result.skipped_duplicates) == (3, 0, 0)
    rows = repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF)
    assert [r.open_time for r in rows] == [T0 + TF.delta * i for i in range(3)]
    assert all(r.open_time.tzinfo is not None and r.open_time.utcoffset() == timedelta(0) for r in rows)
    assert all(r.close_time.utcoffset() == timedelta(0) for r in rows)
    first = rows[0]
    assert first.is_final is True and first.source == "synthetic_test_fixture"
    assert first.quote_volume == Decimal("1050.25") and first.trade_count == 42


def test_decimal_precision_is_preserved(engine):
    repo = CandleRepository(engine)
    c = synthetic_candle("BTCUSDT", TF, T0)
    from dataclasses import replace

    precise = replace(
        c,
        open=Decimal("0.00001234"),
        low=Decimal("0.00001230"),
        high=Decimal("0.00001299"),
        close=Decimal("0.00001255"),
        volume=Decimal("123456789012.12345678"),
    )
    repo.save_candles([precise])
    row = repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF)[0]
    assert row.open == Decimal("0.00001234")
    if engine.dialect.name == "postgresql":
        # NUMERIC is exact on PostgreSQL. SQLite stores floats, so this large
        # 20-significant-digit value can only be asserted exactly there.
        assert row.volume == Decimal("123456789012.12345678")


def test_duplicates_are_not_stored_twice(engine):
    repo = CandleRepository(engine)
    repo.save_candles(candles(3))
    again = repo.save_candles(candles(3))
    assert (again.inserted, again.skipped_duplicates) == (0, 3)
    assert len(repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF, limit=100)) == 3


def test_duplicates_inside_one_batch(engine):
    repo = CandleRepository(engine)
    result = repo.save_candles(candles(2) + candles(2))
    assert (result.inserted, result.skipped_duplicates) == (2, 2)


def test_final_candle_is_immutable(engine):
    from dataclasses import replace

    repo = CandleRepository(engine)
    original = synthetic_candle("BTCUSDT", TF, T0)
    repo.save_candles([original])
    repo.save_candles([replace(original, close=original.high)])
    assert repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF)[0].close == original.close


def test_provisional_candles_dropped_by_default(engine):
    repo = CandleRepository(engine)
    current = TF.floor(NOW)
    prov = synthetic_candle("BTCUSDT", TF, current)
    assert prov.is_final is False
    result = repo.save_candles([prov])
    assert result.skipped_provisional == 1 and result.inserted == 0
    assert repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF, include_provisional=True) == []


def test_provisional_stored_when_requested_marked_and_later_finalized(engine):
    from dataclasses import replace

    repo = CandleRepository(engine)
    prov = synthetic_candle("BTCUSDT", TF, TF.floor(NOW))
    assert repo.save_candles([prov], include_provisional=True).inserted == 1
    assert repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF) == []  # hidden by default
    stored = repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF, include_provisional=True)
    assert [r.is_final for r in stored] == [False]

    final = replace(prov, is_final=True, close=prov.high)
    result = repo.save_candles([final])
    assert (result.inserted, result.updated) == (0, 1)
    row = repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF)[0]
    assert row.is_final is True and row.close == prov.high


def test_invalid_candle_is_rejected_before_storage(engine):
    from dataclasses import replace

    from app.market_data.validation import CandleValidationError

    repo = CandleRepository(engine)
    bad = replace(synthetic_candle("BTCUSDT", TF, T0), high=Decimal("1"))
    with pytest.raises(CandleValidationError):
        repo.save_candles([bad])
    assert repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF) == []


def test_get_candles_limit_returns_latest_ascending_and_isolates_series(engine):
    repo = CandleRepository(engine)
    repo.save_candles(candles(5) + candles(2, symbol="ETHUSDT"))
    rows = repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", TF, limit=2)
    assert [r.open_time for r in rows] == [T0 + TF.delta * 3, T0 + TF.delta * 4]
    assert len(repo.get_candles(FAKE_EXCHANGE, "ETHUSDT", TF)) == 2
    assert repo.get_candles(FAKE_EXCHANGE, "BTCUSDT", Timeframe.M5) == []
    assert repo.get_candles("other_exchange", "BTCUSDT", TF) == []


def test_naive_datetime_is_rejected(engine):
    from dataclasses import replace

    repo = CandleRepository(engine)
    naive = replace(synthetic_candle("BTCUSDT", TF, T0), open_time=datetime(2026, 1, 15, 6, 0))
    with pytest.raises(Exception):  # noqa: B017 - either validation or the column type rejects it
        repo.save_candles([naive])
