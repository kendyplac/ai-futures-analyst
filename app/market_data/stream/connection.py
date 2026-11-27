"""One resilient WebSocket connection: connect, subscribe, heartbeat, reconnect.

Reliability rules implemented here:

* connection timeout; every failure is classified (timeout, network, handshake,
  closed, heartbeat) and stored, never swallowed silently;
* OKX keepalive: if nothing arrives for ``heartbeat_seconds`` the text frame ``ping`` is
  sent and any reply (normally ``pong``) must arrive within another interval, otherwise
  the connection is considered dead and re-created;
* exponential backoff with a ceiling between attempts, reset only after the previous
  connection stayed healthy for ``stable_after_seconds`` (no hot reconnect loops);
* full re-subscription after every reconnect;
* cancellation- and shutdown-safe: the socket is always closed, ``CancelledError`` is
  re-raised, and a stop request interrupts both reading and backoff sleeping;
* a single run loop per manager (a second concurrent ``run()`` is refused).
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlparse

from app.market_data.stream.backoff import Backoff
from app.market_data.stream.state import ConnectionState

logger = logging.getLogger(__name__)

SUBSCRIBE_CHUNK = 20  # args per subscribe request (OKX limit: 480 requests/hour/connection)


class WsLike(Protocol):
    async def send(self, message: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


ConnectFn = Callable[[str, float], Awaitable[WsLike]]
MessageHandler = Callable[[str, str | bytes], Awaitable[None]]
Hook = Callable[[str], Awaitable[None]]


class ReconnectRequested(Exception):
    """Raised by a handler to make the manager reconnect (e.g. OKX service-upgrade notice)."""


class HeartbeatTimeout(Exception):
    pass


async def default_connect(url: str, timeout: float) -> WsLike:
    from websockets.asyncio.client import connect

    # Library keepalive is disabled: OKX's own protocol (server ping frames answered
    # automatically + our text 'ping' watchdog) is used instead.
    return await connect(url, open_timeout=timeout, ping_interval=None, max_size=2**20)


def classify_error(exc: BaseException) -> str:
    """Stable, secret-free error category for status and logs."""
    name = type(exc).__name__
    if isinstance(exc, HeartbeatTimeout):
        return "heartbeat_timeout"
    if isinstance(exc, ReconnectRequested):
        return f"reconnect_requested:{exc}"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "connect_timeout"
    if name in ("ConnectionClosedOK", "ConnectionClosedError", "ConnectionClosed"):
        code = getattr(getattr(exc, "rcvd", None), "code", None)
        return f"connection_closed(code={code})" if code is not None else "connection_closed"
    if name == "InvalidStatus":
        status = getattr(getattr(exc, "response", None), "status_code", "?")
        return f"handshake_rejected(http={status})"
    if isinstance(exc, OSError):
        return f"network({name})"
    return f"error({name})"


class ConnectionManager:
    def __init__(
        self,
        *,
        name: str,
        url: str,
        subscriptions: list[dict[str, str]],
        on_message: MessageHandler,
        state: ConnectionState,
        connect: ConnectFn = default_connect,
        on_connected: Hook | None = None,
        on_disconnected: Hook | None = None,
        connect_timeout: float = 10.0,
        heartbeat_seconds: float = 20.0,
        backoff: Backoff | None = None,
        stable_after_seconds: float = 30.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.name = name
        self._url = url
        self._subs = subscriptions
        self._on_message = on_message
        self.state = state
        self._connect = connect
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._connect_timeout = connect_timeout
        self._heartbeat = heartbeat_seconds
        self._backoff = backoff or Backoff(1.0, 60.0)
        self._stable_after = stable_after_seconds
        self._clock = clock
        self._monotonic = monotonic
        self._sleep_override = sleep
        self._stop = asyncio.Event()
        self._running = False
        self._ws: WsLike | None = None
        self.state.url_host = urlparse(url).hostname or ""

    # ------------------------------------------------------------- control

    def request_stop(self) -> None:
        self._stop.set()

    async def _sleep(self, delay: float) -> None:
        if self._sleep_override is not None:
            await self._sleep_override(delay)
            return
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    # ----------------------------------------------------------------- run

    async def run(self) -> None:
        if self._running:
            raise RuntimeError(f"connection '{self.name}' is already running")
        self._running = True
        try:
            while not self._stop.is_set():
                await self._run_once()
                if self._stop.is_set():
                    break
                delay = self._backoff.next_delay()
                logger.info("[%s] reconnecting in %.1fs", self.name, delay)
                await self._sleep(delay)
        finally:
            self._running = False
            await self._close_ws()
            self.state.connected = False

    async def _run_once(self) -> None:
        st = self.state
        st.connect_attempts += 1
        connected_at: float | None = None
        try:
            self._ws = await asyncio.wait_for(
                self._connect(self._url, self._connect_timeout), timeout=self._connect_timeout + 5
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified and reported
            self._record_error(exc)
            return
        try:
            first = st.connect_attempts == 1 and st.reconnects == 0 and st.last_disconnect_at is None
            st.connected, st.connected_since = True, self._clock()
            if not first:
                st.reconnects += 1
            connected_at = self._monotonic()
            logger.info("[%s] connected to %s", self.name, st.url_host)
            await self._subscribe_all()
            if self._on_connected is not None:
                await self._on_connected(self.name)
            await self._read_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._record_error(exc)
        finally:
            st.connected, st.connected_since = False, None
            st.last_disconnect_at = self._clock()
            await self._close_ws()
            if connected_at is not None and self._monotonic() - connected_at >= self._stable_after:
                self._backoff.reset()
            if self._on_disconnected is not None:
                try:
                    await self._on_disconnected(self.name)
                except Exception:  # noqa: BLE001
                    logger.exception("[%s] on_disconnected hook failed", self.name)

    def _record_error(self, exc: BaseException) -> None:
        category = classify_error(exc)
        self.state.last_error, self.state.last_error_at = category, self._clock()
        if self._stop.is_set():
            logger.info("[%s] stopped (%s)", self.name, category)
        else:
            logger.warning("[%s] connection problem: %s", self.name, category)

    async def _subscribe_all(self) -> None:
        assert self._ws is not None
        for i in range(0, len(self._subs), SUBSCRIBE_CHUNK):
            chunk = self._subs[i : i + SUBSCRIBE_CHUNK]
            await self._ws.send(json.dumps({"op": "subscribe", "args": chunk}))

    async def _read_loop(self) -> None:
        assert self._ws is not None
        ws = self._ws
        while not self._stop.is_set():
            raw = await self._recv_with_heartbeat(ws)
            if raw is None:  # stop requested while waiting
                return
            self.state.last_message_at = self._clock()
            self.state.messages += 1
            try:
                await self._on_message(self.name, raw)
            except (asyncio.CancelledError, ReconnectRequested):
                raise
            except Exception:  # noqa: BLE001 - one bad message must not drop the connection
                logger.exception("[%s] message handler failed", self.name)

    async def _recv_with_heartbeat(self, ws: WsLike) -> str | bytes | None:
        recv = asyncio.ensure_future(ws.recv())
        stop = asyncio.ensure_future(self._stop.wait())
        try:
            for attempt in (1, 2):
                done, _ = await asyncio.wait({recv, stop}, timeout=self._heartbeat, return_when=asyncio.FIRST_COMPLETED)
                if recv in done:
                    return recv.result()
                if stop in done:
                    return None
                if attempt == 1:  # idle: probe with OKX's text ping, then wait once more
                    await ws.send("ping")
            raise HeartbeatTimeout()
        finally:
            for fut in (recv, stop):
                if not fut.done():
                    fut.cancel()
            await asyncio.gather(recv, stop, return_exceptions=True)

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(), timeout=5)
            except Exception:  # noqa: BLE001 - closing is best-effort
                pass


def conn_args(channel: str, inst_ids: list[str]) -> list[dict[str, Any]]:
    return [{"channel": channel, "instId": i} for i in inst_ids]
