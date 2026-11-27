"""Stream service end to end with a fake WebSocket and a fake exchange REST adapter.

Everything here is synthetic (source label ``synthetic_test_fixture``); it tests behaviour, not
market data. Real-network results are reported separately.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from app.config.settings import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.repository import CandleRepository
from app.market_data.stream.lock import SingleInstanceLock
from app.market_data.stream.service import StreamService
from app.market_data.stream.snapshots import SnapshotRepository
from app.market_data.timeframes import Timeframe
from tests.market_helpers import contract, synthetic_candle
from tests.stream_helpers import ScriptedConnect, eventually, run
from tests.test_okx_integration import BackwardFake

TF = Timeframe.M1
PUB, BIZ = "wss://ws.okx.com/ws/v5/public", "wss://ws.okx.com/ws/v5/business"
BTC, ETH, AAPL = "BTC-USDT-SWAP", "ETH-USDT-SWAP", "AAPL-USDT-SWAP"
T = lambda h, m, s=0: datetime(2026, 1, 15, h, m, s, tzinfo=UTC)  # noqa: E731


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def make_settings(**kw):
    base = dict(
        stream_enabled=True, stream_symbols=[BTC, ETH, AAPL], stream_timeframes=["1m"],
        stream_snapshot_interval_seconds=0.05, stream_heartbeat_seconds=5,
        stream_reconnect_base_seconds=0.01, stream_reconnect_max_seconds=0.02,
        stream_recovery_retry_seconds=0.02, stream_lock_retry_seconds=0.02,
        stream_recovery_max_candles=10,
    )
    base.update(kw)
    return Settings(_env_file=None, **base)


def make_service(engine, connect, clock=None, adapter=None, **settings_kw):
    clock = clock or Clock(T(12, 7, 30))
    adapter = adapter or BackwardFake(
        [contract(BTC), contract(ETH), contract(AAPL, asset_class="equity")], now=clock.now
    )
    svc = StreamService(settings=make_settings(**settings_kw), engine=engine, adapter=adapter, connect=connect, clock=clock)
    return svc, adapter, clock


def stored(engine, symbol=BTC):
    return [c.open_time for c in CandleRepository(engine).get_candles("okx", symbol, TF, limit=5000)]


def seed(engine, minutes, symbol=BTC):
    CandleRepository(engine).save_candles(
        [synthetic_candle(symbol, TF, T(12, 0) + timedelta(minutes=m), now=T(12, 59), exchange="okx") for m in minutes]
    )


def ws_candle_frame(symbol, minute, confirm):
    ts = int((T(12, 0) + timedelta(minutes=minute)).timestamp() * 1000)
    row = [str(ts), "100", "102", "98", "101", "5", "0.5", "50", confirm]
    return json.dumps({"arg": {"channel": "candle1m", "instId": symbol}, "data": [row]})


async def start(svc):
    task = asyncio.create_task(svc.run())
    return task


async def stop(svc, task):
    svc.request_stop()
    await asyncio.wait_for(task, 5)


def test_subscribes_only_valid_instruments_and_publishes_status(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, adapter, _ = make_service(stream_engine, connect, stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: len(svc.state.acked_subscriptions) == 4)
        pub = [a["instId"] for a in connect.by_url[PUB][0].subscribed_args()]
        biz = connect.by_url[BIZ][0].subscribed_args()
        assert pub == [BTC, ETH] and [a["channel"] for a in biz] == ["candle1m", "candle1m"]
        assert AAPL not in pub  # tokenized stock: reported, never subscribed
        await eventually(
            lambda: ((SnapshotRepository(stream_engine).load("okx") or ({}, 0))[0].get("subscriptions") or {}).get("active") == 4
        )
        payload, updated = SnapshotRepository(stream_engine).load("okx")
        assert payload["subscriptions"] == {"requested": 4, "active": 4, "failed": {}}
        assert payload["instruments"] == [BTC, ETH]
        assert payload["unavailable_instruments"] == {AAPL: "not_crypto(asset_class=equity)"}
        assert payload["connections"]["public"]["connected"] and payload["connections"]["business"]["connected"]
        await stop(svc, task)
        final, _ = SnapshotRepository(stream_engine).load("okx")
        assert final["state"] == "stopped" and all(s.closed for s in connect.sockets)
        assert not final["connections"]["public"]["connected"]

    run(main())


def test_reconnect_resubscribes_and_recovers_the_missed_period_via_rest(stream_engine):
    async def main():
        clock = Clock(T(12, 7, 30))
        seed(stream_engine, range(0, 1))  # one stored candle at 12:00
        connect = ScriptedConnect()
        svc, adapter, _ = make_service(stream_engine, connect, clock, stream_symbols=[BTC])
        task = await start(svc)
        await eventually(lambda: svc.state.recovery["runs"] >= 1)
        # Startup catch-up filled everything up to the last closed bar (12:06), nothing duplicated.
        assert stored(stream_engine)[-1] == T(12, 6) and stored(stream_engine) == sorted(set(stored(stream_engine)))
        first_calls = len(adapter.calls)
        # --- the business connection dies; time passes while it is down ---
        clock.now = adapter.now = T(12, 10, 30)
        connect.by_url[BIZ][0].drop()
        await eventually(lambda: len(connect.by_url[BIZ]) == 2 and svc.state.recovery["runs"] >= 2)
        await eventually(lambda: stored(stream_engine)[-1] == T(12, 9))
        assert connect.by_url[BIZ][1].subscribed_args() == connect.by_url[BIZ][0].subscribed_args()  # resubscribed
        times = stored(stream_engine)
        assert times == sorted(set(times)), "duplicates or disorder after recovery"
        assert times[0] == T(11, 57) and times[-1] == T(12, 9) and all(b - a == timedelta(minutes=1) for a, b in zip(times, times[1:]))  # contiguous
        assert adapter.calls[first_calls]["start"] == T(12, 7)  # only the missing tail was requested
        d = svc.state.last_disconnect
        assert d["connection"] == "business" and d["from"] and d["to"] and d["duration_seconds"] >= 0
        assert svc.state.connections["business"].reconnects == 1
        assert svc.state.recovery["recovered_candles_total"] >= 9
        await stop(svc, task)

    run(main())


def test_gap_between_live_candles_is_filled_from_rest_without_duplicates(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, adapter, _ = make_service(stream_engine, connect, stream_symbols=[BTC], stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: svc.state.connections.get("business") and svc.state.connections["business"].connected)
        biz = connect.by_url[BIZ][0]
        biz.push(ws_candle_frame(BTC, 3, "1"))
        await eventually(lambda: svc.state.counters["confirmed_saved"] == 1)
        biz.push(ws_candle_frame(BTC, 6, "1"))  # minutes 4 and 5 never arrived over the socket
        await eventually(lambda: svc.state.recovery["runs"] >= 1)
        await eventually(lambda: len(stored(stream_engine)) == 10)
        times = stored(stream_engine)
        assert times == [T(11, 57) + timedelta(minutes=i) for i in range(10)]  # 11:57 .. 12:06 contiguous
        repo = CandleRepository(stream_engine)
        sources = {c.open_time.minute: c.source for c in repo.get_candles("okx", BTC, TF, limit=100)}
        assert sources[3] == "okx_ws_v5" and sources[6] == "okx_ws_v5"  # live candles kept, not overwritten
        assert sources[4] == sources[5] == "synthetic_test_fixture"  # recovered through REST
        assert svc.state.counters["gaps_detected"] == 1
        await stop(svc, task)

    run(main())


def test_rest_recovery_failure_is_retried_and_reported(stream_engine):
    async def main():
        class Flaky(BackwardFake):
            failures = 0

            def fetch_candles(self, *a, **kw):
                if self.failures < 2:
                    self.failures += 1
                    raise ExchangeError(FailureCategory.TIMEOUT)
                return super().fetch_candles(*a, **kw)

        clock = Clock(T(12, 7, 30))
        adapter = Flaky([contract(BTC)], now=clock.now)
        svc, _, _ = make_service(stream_engine, ScriptedConnect(), clock, adapter, stream_symbols=[BTC])
        seen_errors = []
        task = await start(svc)
        await eventually(lambda: seen_errors.append(svc.state.recovery["last_error"]) or len(stored(stream_engine)) == 10)
        assert adapter.failures == 2 and "timeout" in seen_errors  # failed twice, reported, retried
        await eventually(lambda: svc.state.recovery["last_error"] is None)
        await stop(svc, task)

    run(main())


def test_service_upgrade_notice_triggers_reconnect_and_malformed_frames_are_survived(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, *_ = make_service(stream_engine, connect, stream_symbols=[BTC], stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: svc.state.connections.get("public") and svc.state.connections["public"].connected)
        pub = connect.by_url[PUB][0]
        for junk in ("garbage", "[]", '{"arg":{"channel":"tickers","instId":"BTC-USDT-SWAP"},"data":[{"last":"NaN"}]}'):
            pub.push(junk)
        await eventually(lambda: svc.state.counters["malformed"] == 3)
        assert len(connect.by_url[PUB]) == 1  # still the same connection
        pub.push(json.dumps({"event": "notice", "code": "64008", "msg": "upgrade"}))
        await eventually(lambda: len(connect.by_url[PUB]) == 2)
        assert svc.state.counters["service_notices"] == 1
        await stop(svc, task)

    run(main())


def test_ticker_flow_updates_status_and_latest(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, *_ = make_service(stream_engine, connect, stream_symbols=[BTC], stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: svc.state.connections.get("public") and svc.state.connections["public"].connected)
        row = {"instId": BTC, "last": "61000.5", "volCcy24h": "100", "ts": str(int(T(12, 7).timestamp() * 1000))}
        connect.by_url[PUB][0].push(json.dumps({"arg": {"channel": "tickers", "instId": BTC}, "data": [row]}))
        await eventually(lambda: BTC in svc.state.tickers)
        await eventually(lambda: "last_ticker_at" in (SnapshotRepository(stream_engine).load("okx") or ({}, 0))[0] and
                         SnapshotRepository(stream_engine).load("okx")[0]["tickers"].get(BTC))
        assert SnapshotRepository(stream_engine).load("okx")[0]["tickers"][BTC]["last"] == "61000.5"
        await stop(svc, task)

    run(main())


# ---- lifecycle: shutdown, cancellation, duplicates, leadership

def test_graceful_shutdown_releases_lock_and_allows_a_clean_restart(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, *_ = make_service(stream_engine, connect, stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: len(svc.state.acked_subscriptions) == 4)
        await stop(svc, task)
        assert svc.state.state == "stopped" and all(s.closed for s in connect.sockets)
        again = SingleInstanceLock(stream_engine, "afa-stream-okx")
        assert again.try_acquire()  # the lock was released
        again.release()

    run(main())


def test_cancellation_closes_sockets_and_releases_lock(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, *_ = make_service(stream_engine, connect, stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: len(svc.state.acked_subscriptions) == 4)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert all(s.closed for s in connect.sockets)
        assert SnapshotRepository(stream_engine).load("okx")[0]["state"] == "stopped"
        lock = SingleInstanceLock(stream_engine, "afa-stream-okx")
        assert lock.try_acquire()
        lock.release()

    run(main())


def test_second_run_in_the_same_process_is_refused(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, *_ = make_service(stream_engine, connect, stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: svc.state.state == "running")
        with pytest.raises(RuntimeError):
            await svc.run()
        assert len(connect.by_url[PUB]) == 1 and len(connect.by_url[BIZ]) == 1
        await stop(svc, task)

    run(main())


def test_second_instance_stays_in_standby_and_takes_over_after_the_leader_stops(stream_engine):
    async def main():
        leader_conn, follower_conn = ScriptedConnect(), ScriptedConnect()
        a, *_ = make_service(stream_engine, leader_conn, stream_recover_on_connect=False)
        b, *_ = make_service(stream_engine, follower_conn, stream_recover_on_connect=False)
        ta = await start(a)
        await eventually(lambda: a.state.state == "running")
        tb = await start(b)
        await eventually(lambda: b.state.state == "standby")
        await asyncio.sleep(0.2)
        assert follower_conn.calls == [] and b.state.state == "standby"  # no duplicate connections
        a.request_stop()
        await asyncio.wait_for(ta, 5)
        await eventually(lambda: len(follower_conn.calls) == 2, timeout=5)  # failover
        assert b.state.state == "running"
        await stop(b, tb)

    run(main())


def test_no_valid_instruments_fails_loudly_without_connecting(stream_engine):
    async def main():
        connect = ScriptedConnect()
        svc, *_ = make_service(stream_engine, connect, stream_symbols=[AAPL, "GONE-USDT-SWAP"])
        await asyncio.wait_for(svc.run(), 5)
        assert svc.fatal_error == "no_valid_instruments" and connect.calls == []
        assert SnapshotRepository(stream_engine).load("okx")[0]["state"] == "stopped"

    run(main())


def test_universe_resolution_is_retried_when_rest_is_down(stream_engine):
    async def main():
        class Down(BackwardFake):
            tries = 0

            def list_contracts(self):
                self.tries += 1
                if self.tries <= 2:
                    raise ExchangeError(FailureCategory.NETWORK)
                return super().list_contracts()

        clock = Clock(T(12, 7, 30))
        adapter = Down([contract(BTC)], now=clock.now)
        svc, *_ = make_service(stream_engine, ScriptedConnect(), clock, adapter, stream_symbols=[BTC], stream_recover_on_connect=False)
        task = await start(svc)
        await eventually(lambda: svc.state.state == "running", timeout=5)
        assert adapter.tries == 3
        await stop(svc, task)

    run(main())


def test_embedded_mode_starts_and_stops_with_the_application(engine, monkeypatch):
    import app.main as main_module
    from fastapi.testclient import TestClient

    events = []

    class FakeStream:
        def __init__(self):
            self._stop = asyncio.Event()

        async def run(self):
            events.append("started")
            await self._stop.wait()
            events.append("finished")

        def request_stop(self):
            events.append("stop_requested")
            self._stop.set()

    settings = make_settings(stream_embedded=True)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "get_engine", lambda: engine)
    monkeypatch.setattr(main_module, "create_embedded_stream", lambda s, e: FakeStream())
    with TestClient(main_module.create_app()):
        pass
    assert events == ["started", "stop_requested", "finished"]
    events.clear()
    monkeypatch.setattr(main_module, "get_settings", lambda: make_settings(stream_embedded=False))
    with TestClient(main_module.create_app()):
        pass
    assert events == []  # not embedded -> nothing starts inside the API process


def test_stale_snapshot_write_never_overwrites_a_newer_one(stream_engine):
    """Regression: a cancelled flush still running in a thread must not undo the final 'stopped' status."""
    svc, *_ = make_service(stream_engine, ScriptedConnect())
    now = T(12, 0)
    svc._write_snapshot(2, {"state": "stopped"}, now)
    svc._write_snapshot(1, {"state": "running"}, now)  # older snapshot finishing late
    assert SnapshotRepository(stream_engine).load("okx")[0]["state"] == "stopped"
    svc._write_snapshot(3, {"state": "running"}, now)  # a genuinely newer one is still accepted
    assert SnapshotRepository(stream_engine).load("okx")[0]["state"] == "running"
