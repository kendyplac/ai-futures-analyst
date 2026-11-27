"""Data integrity of the stream: persistence policy, duplicates, ordering, gaps.

Synthetic candles except ``test_replay_of_real_recorded_session``, which feeds REAL recorded frames.
"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.database.models import MarketCandle
from app.market_data.models import Ticker
from app.market_data.repository import CandleRepository
from app.market_data.stream.messages import CandleUpdate, TickerUpdate, parse_message
from app.market_data.stream.processor import StreamProcessor
from app.market_data.stream.state import StreamState
from app.market_data.timeframes import Timeframe, from_millis
from tests.market_helpers import synthetic_candle
from tests.stream_helpers import real_frames, run

TF = Timeframe.M1
T0 = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
SYM = "BTC-USDT-SWAP"
NOW = datetime(2026, 1, 15, 12, 30, tzinfo=UTC)


def candle(minute: int, *, final: bool, symbol=SYM):
    c = synthetic_candle(symbol, TF, T0 + timedelta(minutes=minute), exchange="okx")
    return replace(c, is_final=final, source="okx_ws_v5")


def make(engine):
    gaps = []
    state = StreamState("okx", NOW)
    repo = CandleRepository(engine)
    proc = StreamProcessor(state=state, repository=repo, on_gap=lambda s, tf: gaps.append((s, tf.value)), clock=lambda: NOW)
    return proc, state, repo, gaps


def rows(engine):
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(MarketCandle))


def ticker(sec: int, price="100"):
    return Ticker("okx", SYM, Decimal(price), Decimal("5"), T0 + timedelta(seconds=sec), "okx_ws_v5")


def test_interim_updates_never_touch_the_database(engine):
    async def main():
        proc, state, repo, _ = make(engine)
        for _ in range(20):
            await proc.handle_candle(candle(0, final=False))
        assert rows(engine) == 0
        assert state.open_candles[(SYM, "1m")][0].open_time == T0
        assert state.counters["candle_updates"] == 20 and state.counters["confirmed_saved"] == 0

    run(main())


def test_confirmed_candle_is_persisted_once_and_clears_open_state(engine):
    async def main():
        proc, state, repo, gaps = make(engine)
        await proc.handle_candle(candle(0, final=False))
        await proc.handle_candle(candle(0, final=True))
        assert rows(engine) == 1 and state.counters["confirmed_saved"] == 1
        assert (SYM, "1m") not in state.open_candles
        assert state.last_confirmed["open_time"].startswith("2026-01-15T12:00:00")
        stored = repo.get_candles("okx", SYM, TF)[0]
        assert stored.is_final and stored.source == "okx_ws_v5" and gaps == []

    run(main())


def test_duplicate_confirmed_candle_is_ignored(engine):
    async def main():
        proc, state, *_ = make(engine)
        await proc.handle_candle(candle(0, final=True))
        await proc.handle_candle(candle(0, final=True))
        assert rows(engine) == 1 and state.counters["duplicates_ignored"] == 1

    run(main())


def test_out_of_order_updates_cannot_overwrite_newer_data(engine):
    async def main():
        proc, state, repo, _ = make(engine)
        await proc.handle_candle(candle(5, final=False))
        await proc.handle_candle(candle(4, final=False))  # older bar than the open one
        assert state.open_candles[(SYM, "1m")][0].open_time == T0 + timedelta(minutes=5)
        await proc.handle_candle(candle(3, final=True))
        await proc.handle_candle(candle(3, final=False))  # late update of an already closed bar
        await proc.handle_candle(candle(2, final=True))  # older confirmed candle
        assert state.counters["out_of_order_ignored"] == 3
        assert [c.open_time for c in repo.get_candles("okx", SYM, TF, limit=10)] == [T0 + timedelta(minutes=3)]

    run(main())


def test_ticker_out_of_order_is_ignored_and_latest_kept():
    state = StreamState("okx", NOW)
    proc = StreamProcessor(state=state, repository=None, on_gap=lambda *a: None, clock=lambda: NOW)
    proc.handle_ticker(ticker(10, "101"))
    proc.handle_ticker(ticker(5, "99"))  # older exchange timestamp
    proc.handle_ticker(ticker(11, "102"))
    assert state.tickers[SYM][0].last_price == Decimal("102")
    assert state.counters["out_of_order_ignored"] == 1 and state.counters["tickers"] == 2
    assert state.last_ticker_at == NOW


def test_gap_between_confirmed_candles_is_reported_once(engine):
    async def main():
        proc, state, _, gaps = make(engine)
        await proc.handle_candle(candle(0, final=True))
        await proc.handle_candle(candle(1, final=True))  # contiguous: no gap
        assert gaps == []
        await proc.handle_candle(candle(4, final=True))  # 2 and 3 missing
        assert gaps == [(SYM, "1m")] and state.counters["gaps_detected"] == 1
        assert rows(engine) == 3

    run(main())


def test_missed_confirmation_is_detected_when_next_bar_starts(engine):
    async def main():
        proc, state, _, gaps = make(engine)
        await proc.handle_candle(candle(0, final=False))
        await proc.handle_candle(candle(0, final=False))
        assert gaps == []
        await proc.handle_candle(candle(1, final=False))  # bar 0 never confirmed
        assert gaps == [(SYM, "1m")] and rows(engine) == 0

    run(main())


def test_database_failure_queues_recovery_and_allows_retry(engine):
    async def main():
        proc, state, repo, gaps = make(engine)
        original = repo.save_candles

        def boom(*a, **k):
            raise RuntimeError("db down")

        repo.save_candles = boom
        await proc.handle_candle(candle(0, final=True))
        assert state.counters["persist_errors"] == 1 and gaps == [(SYM, "1m")] and rows(engine) == 0
        repo.save_candles = original  # database is back: the same candle is accepted, not "duplicate"
        await proc.handle_candle(candle(0, final=True))
        assert rows(engine) == 1 and state.counters["duplicates_ignored"] == 0

    run(main())


def test_replay_of_real_recorded_session(engine):
    """REAL frames: two real confirmations (BTC, ETH) must be stored with the exact recorded values."""

    async def main():
        proc, state, repo, gaps = make(engine)
        confirmed_raw = {}
        for rec in real_frames("business"):
            if rec["raw"] == "pong":
                continue
            for msg in parse_message(rec["raw"]):
                if isinstance(msg, CandleUpdate):
                    await proc.handle_candle(msg.candle)
                    if msg.candle.is_final:
                        confirmed_raw[msg.candle.symbol] = json.loads(rec["raw"])["data"][0]
        for rec in real_frames("public"):
            if rec["raw"] != "pong":
                for msg in parse_message(rec["raw"]):
                    if isinstance(msg, TickerUpdate):
                        proc.handle_ticker(msg.ticker)
        assert set(confirmed_raw) == {"BTC-USDT-SWAP", "ETH-USDT-SWAP"}
        assert rows(engine) == 2 and gaps == [] and state.counters["malformed"] == 0
        for symbol, raw in confirmed_raw.items():
            (stored,) = repo.get_candles("okx", symbol, TF)
            assert stored.open_time == from_millis(int(raw[0])) and stored.is_final
            assert (stored.open, stored.high, stored.low, stored.close) == tuple(Decimal(x) for x in raw[1:5])
            assert stored.volume == Decimal(raw[6]).quantize(Decimal("1e-10")) or stored.volume == Decimal(raw[6])
        # the next (still forming) bar is tracked in memory only
        assert len(state.open_candles) == 2 and all(not c.is_final for c, _ in state.open_candles.values())
        assert {"BTC-USDT-SWAP", "ETH-USDT-SWAP"} <= set(state.tickers)

    run(main())
