import asyncio
import json
import random

import pytest
from websockets.exceptions import ConnectionClosedError

from app.market_data.stream.backoff import Backoff
from app.market_data.stream.connection import (
    ConnectionManager,
    HeartbeatTimeout,
    ReconnectRequested,
    classify_error,
)
from app.market_data.stream.state import ConnectionState
from tests.stream_helpers import ScriptedConnect, eventually, run

SUBS = [{"channel": "tickers", "instId": f"I{i}-USDT-SWAP"} for i in range(45)]


def make(connect, handler=None, **kw):
    received, delays = [], []

    async def default_handler(name, raw):
        received.append(raw)

    async def fake_sleep(delay):
        delays.append(delay)
        await asyncio.sleep(0)

    state = ConnectionState("public", "")
    kw.setdefault("heartbeat_seconds", 0.05)
    kw.setdefault("backoff", Backoff(1.0, 8.0, jitter=0.0))
    mgr = ConnectionManager(
        name="public", url="wss://ws.test/ws/v5/public", subscriptions=SUBS,
        on_message=handler or default_handler, state=state, connect=connect, sleep=fake_sleep, **kw,
    )
    mgr.received, mgr.delays = received, delays
    return mgr


# ---- backoff

def test_backoff_grows_exponentially_is_capped_and_resets():
    b = Backoff(1.0, 10.0, jitter=0.0)
    assert [b.next_delay() for _ in range(6)] == [1, 2, 4, 8, 10, 10]
    b.reset()
    assert b.next_delay() == 1


def test_backoff_jitter_stays_within_bounds():
    b = Backoff(2.0, 100.0, jitter=0.25, rng=random.Random(1).random)
    for attempt in range(8):
        base = min(100.0, 2.0 * 2**attempt)
        assert base <= b.next_delay() <= min(100.0, base * 1.25)


def test_backoff_rejects_bad_parameters():
    with pytest.raises(ValueError):
        Backoff(0, 1)
    with pytest.raises(ValueError):
        Backoff(5, 1)


# ---- subscribe / receive

def test_subscribes_in_chunks_and_delivers_messages():
    async def main():
        connect = ScriptedConnect(on_send=None, on_open=lambda ws, i, u: ws.push('{"hello": 1}'))
        mgr = make(connect)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: mgr.received)
        mgr.request_stop()
        await asyncio.wait_for(task, 2)
        ws = connect.sockets[0]
        ops = [json.loads(m) for m in ws.sent]
        assert [len(o["args"]) for o in ops] == [20, 20, 5] and all(o["op"] == "subscribe" for o in ops)
        assert mgr.received == ['{"hello": 1}'] and ws.closed and not mgr.state.connected

    run(main())


# ---- heartbeat

def test_idle_connection_gets_ping_and_stays_up_on_pong():
    async def main():
        connect = ScriptedConnect(on_send=lambda ws, m: ws.push("pong") if m == "ping" else None)
        mgr = make(connect)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: connect.sockets and any(m == "ping" for m in connect.sockets[0].sent))
        await eventually(lambda: mgr.state.messages >= 1)  # the pong
        assert len(connect.sockets) == 1 and mgr.state.connected and mgr.state.last_error is None
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


def test_no_reply_to_ping_means_heartbeat_timeout_and_reconnect():
    async def main():
        connect = ScriptedConnect(on_send=None)  # a silent, dead connection
        mgr = make(connect)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: len(connect.sockets) >= 2, timeout=3)
        assert mgr.state.last_error == "heartbeat_timeout"
        assert connect.sockets[0].closed and "ping" in connect.sockets[0].sent
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


# ---- reconnect / resubscribe / backoff

def test_server_close_reconnects_resubscribes_and_counts():
    async def main():
        connect = ScriptedConnect()
        mgr = make(connect, heartbeat_seconds=5)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: connect.sockets and len(connect.sockets[0].sent) >= 3)
        connect.sockets[0].drop()
        await eventually(lambda: len(connect.sockets) == 2 and len(connect.sockets[1].sent) >= 3)
        assert connect.sockets[1].subscribed_args() == SUBS == connect.sockets[0].subscribed_args()
        assert mgr.state.reconnects == 1 and mgr.state.last_error.startswith("connection_closed")
        assert mgr.delays == [1.0]
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


def test_failed_connects_back_off_exponentially_then_succeed():
    async def main():
        script = [OSError("boom"), asyncio.TimeoutError(), OSError("boom"), OSError("boom")]
        connect = ScriptedConnect(script)
        mgr = make(connect, heartbeat_seconds=5)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: connect.sockets and mgr.state.connected)
        assert mgr.delays == [1.0, 2.0, 4.0, 8.0]
        assert mgr.state.connect_attempts == 5 and mgr.state.last_error == "network(OSError)"
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


def test_backoff_resets_only_after_a_stable_connection():
    async def main():
        clock = {"t": 0.0}
        connect = ScriptedConnect()
        mgr = make(connect, heartbeat_seconds=5, stable_after_seconds=30, monotonic=lambda: clock["t"])
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: connect.sockets)
        connect.sockets[0].drop()  # dies immediately: unstable
        await eventually(lambda: len(connect.sockets) == 2)
        clock["t"] = 100.0  # second connection lives "long enough"
        connect.sockets[1].drop()
        await eventually(lambda: len(connect.sockets) == 3)
        assert mgr.delays == [1.0, 1.0]  # not 1, 2: the stable connection reset the backoff
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


def test_handler_exception_does_not_drop_the_connection():
    async def main():
        seen = []

        async def handler(name, raw):
            seen.append(raw)
            if raw == "bad":
                raise ValueError("handler bug")

        connect = ScriptedConnect(on_send=None)
        mgr = make(connect, handler, heartbeat_seconds=5)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: connect.sockets)
        connect.sockets[0].push("bad")
        connect.sockets[0].push("good")
        await eventually(lambda: seen == ["bad", "good"])
        assert len(connect.sockets) == 1
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


def test_reconnect_requested_by_handler_reconnects_without_error_loop():
    async def main():
        async def handler(name, raw):
            if raw == "upgrade":
                raise ReconnectRequested("service_upgrade")

        connect = ScriptedConnect(on_send=None)
        mgr = make(connect, handler, heartbeat_seconds=5)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: connect.sockets)
        connect.sockets[0].push("upgrade")
        await eventually(lambda: len(connect.sockets) == 2)
        assert mgr.state.last_error == "reconnect_requested:service_upgrade" and connect.sockets[0].closed
        mgr.request_stop()
        await asyncio.wait_for(task, 2)

    run(main())


# ---- shutdown / cancellation / duplicates

def test_graceful_stop_closes_socket_and_returns_promptly():
    async def main():
        connect = ScriptedConnect(on_send=None)
        mgr = make(connect, heartbeat_seconds=30)  # would otherwise wait 30 s for data
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: mgr.state.connected)
        mgr.request_stop()
        await asyncio.wait_for(task, 1)
        assert connect.sockets[0].closed and not mgr.state.connected

    run(main())


def test_stop_interrupts_backoff_sleep():
    async def main():
        connect = ScriptedConnect([OSError("down")] * 50)
        state = ConnectionState("public", "")
        mgr = ConnectionManager(  # real (interruptible) sleep, long backoff
            name="public", url="wss://x", subscriptions=[], on_message=lambda n, r: asyncio.sleep(0),
            state=state, connect=connect, backoff=Backoff(30, 60, jitter=0.0))
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: state.connect_attempts >= 1)
        mgr.request_stop()
        await asyncio.wait_for(task, 1)

    run(main())


def test_task_cancellation_closes_socket_and_propagates():
    async def main():
        connect = ScriptedConnect(on_send=None)
        mgr = make(connect, heartbeat_seconds=30)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: mgr.state.connected)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert connect.sockets[0].closed and not mgr.state.connected

    run(main())


def test_second_concurrent_run_is_refused():
    async def main():
        connect = ScriptedConnect(on_send=None)
        mgr = make(connect, heartbeat_seconds=30)
        task = asyncio.create_task(mgr.run())
        await eventually(lambda: mgr.state.connected)
        with pytest.raises(RuntimeError):
            await mgr.run()
        assert len(connect.sockets) == 1  # no duplicate connection
        mgr.request_stop()
        await asyncio.wait_for(task, 1)

    run(main())


def test_error_classification_is_secret_free_and_stable():
    assert classify_error(HeartbeatTimeout()) == "heartbeat_timeout"
    assert classify_error(asyncio.TimeoutError()) == "connect_timeout"
    assert classify_error(ConnectionClosedError(None, None)) == "connection_closed"
    assert classify_error(ConnectionResetError("secret-token@host")) == "network(ConnectionResetError)"
    assert "secret" not in classify_error(ConnectionResetError("secret-token@host"))
    assert classify_error(ValueError("x")) == "error(ValueError)"
