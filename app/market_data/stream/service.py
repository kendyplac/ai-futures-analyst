"""Stream orchestration: leadership, universe, connections, recovery and status snapshots.

Process model
-------------
Exactly one stream per exchange should run. It is normally started as its own process
(``python -m app.market_data.stream run``) and reports through a database snapshot that any
API worker can read. Optionally (``AFA_STREAM_EMBEDDED=true``) it runs inside the FastAPI
process; because uvicorn may start several workers, every instance first takes a PostgreSQL
advisory lock - instances that do not get it stay in ``standby`` and never connect.
"""

import asyncio
import logging
import re
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine

from app.config import Settings
from app.market_data.errors import ExchangeError
from app.market_data.exchange import ExchangeAdapter
from app.market_data.okx import OkxSwapAdapter
from app.market_data.repository import CandleRepository
from app.market_data.service import MarketDataService
from app.market_data.stream.backoff import Backoff
from app.market_data.stream.connection import (
    ConnectFn,
    ConnectionManager,
    ReconnectRequested,
    conn_args,
    default_connect,
)
from app.market_data.stream.lock import SingleInstanceLock
from app.market_data.stream.messages import (
    CandleUpdate,
    ErrorEvent,
    MessageError,
    Notice,
    SubscribeAck,
    TickerUpdate,
    candle_channel,
    parse_message,
)
from app.market_data.stream.processor import StreamProcessor
from app.market_data.stream.snapshots import SnapshotRepository
from app.market_data.stream.state import ConnectionState, StreamState, iso
from app.market_data.timeframes import Timeframe
from app.market_data.universe import select_universe

logger = logging.getLogger(__name__)

EXCHANGE = "okx"
_ERR_ARG = re.compile(r"channel:(?P<channel>[\w-]+),instId:(?P<inst>[\w-]+)")


class StreamService:
    def __init__(
        self,
        *,
        settings: Settings,
        engine: Engine,
        adapter: ExchangeAdapter,
        connect: ConnectFn = default_connect,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._s = settings
        self._engine = engine
        self._adapter = adapter
        self._connect = connect
        self._clock = clock
        self._sleep_override = sleep
        self._repo = CandleRepository(engine)
        self._snapshots = SnapshotRepository(engine)
        self._market = MarketDataService(adapter, self._repo, page_size=settings.klines_page_size, clock=clock)
        self._lock = SingleInstanceLock(engine, f"afa-stream-{EXCHANGE}")
        self._stop = asyncio.Event()
        self._running = False
        self._managers: dict[str, ConnectionManager] = {}
        self._pending: set[tuple[str, str]] = set()
        self._recovery_event = asyncio.Event()
        self._series: list[tuple[str, str]] = []
        self._sub_sets: dict[str, set[tuple[str, str]]] = {}
        self._malformed_logged = 0
        self._snapshot_seq = 0  # order in which snapshots were built
        self._snapshot_written = 0  # newest snapshot already stored
        self._snapshot_lock = threading.Lock()
        self.fatal_error: str | None = None
        self.state = StreamState(exchange=EXCHANGE, started_at=clock())
        self.processor = StreamProcessor(
            state=self.state, repository=self._repo, on_gap=self._on_gap, clock=clock
        )

    # ------------------------------------------------------------- control

    def request_stop(self) -> None:
        self._stop.set()
        self._recovery_event.set()
        for manager in self._managers.values():
            manager.request_stop()

    async def _wait(self, delay: float) -> None:
        if self._sleep_override is not None:
            await self._sleep_override(delay)
            return
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> None:
        if self._running:
            raise RuntimeError("stream service is already running in this process")
        self._running = True
        tasks: list[asyncio.Task] = []
        leader = False
        try:
            leader = await self._acquire_leadership()
            if not leader:
                return
            self.state.state = "starting"
            self.state.started_at = self._clock()
            await self._flush()
            if not await self._resolve_universe():
                return
            tasks = self._start_tasks()
            self.state.state = "running"
            await self._flush()
            stop_task = asyncio.ensure_future(self._stop.wait())
            try:
                done, _ = await asyncio.wait({stop_task, *tasks}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stop_task.cancel()
            for t in done:
                if t is not stop_task and not t.cancelled() and t.exception() is not None:
                    self.fatal_error = f"task_failed:{type(t.exception()).__name__}"
                    logger.error("Stream task failed: %r", t.exception())
        finally:
            await self._shutdown(tasks, leader)
            self._running = False

    def close(self) -> None:
        """Release the REST adapter's HTTP client (call after ``run`` has returned)."""
        self._adapter.close()

    # -------------------------------------------------------------- phases

    async def _acquire_leadership(self) -> bool:
        self.state.state = "standby"
        while not self._stop.is_set():
            try:
                if await asyncio.to_thread(self._lock.try_acquire):
                    logger.info("Stream leadership acquired")
                    return True
            except Exception as exc:  # noqa: BLE001
                logger.error("Cannot reach the database for the stream lock: %s", type(exc).__name__)
            logger.info("Another stream instance is active; standing by")
            await self._wait(self._s.stream_lock_retry_seconds)
        return False

    async def _resolve_universe(self) -> bool:
        backoff = Backoff(self._s.stream_reconnect_base_seconds, self._s.stream_reconnect_max_seconds)
        requested = self._s.stream_symbol_list()
        while not self._stop.is_set():
            try:
                contracts = await asyncio.to_thread(self._adapter.list_contracts)
                break
            except ExchangeError as exc:
                self.state.recovery["last_error"] = f"universe:{exc.category.value}"
                logger.error("Cannot resolve the instrument universe: %s", exc.category.value)
                await self._wait(backoff.next_delay())
        else:
            return False
        universe = select_universe(contracts, requested)
        self.state.instruments = universe.selected
        self.state.unavailable_instruments = universe.unavailable
        if universe.unavailable:
            logger.warning("Unavailable instruments (not subscribed): %s", universe.unavailable)
        if not universe.selected:
            self.fatal_error = "no_valid_instruments"
            logger.error("None of the configured instruments is an active USDT crypto swap")
            return False
        return True

    def _start_tasks(self) -> list[asyncio.Task]:
        s, st = self._s, self.state
        st.channels = list(s.stream_channels)
        st.timeframes = list(s.stream_timeframes) if "candles" in s.stream_channels else []
        specs: list[tuple[str, str, list[dict[str, Any]]]] = []
        if "tickers" in s.stream_channels:
            specs.append(("public", s.stream_public_url, conn_args("tickers", st.instruments)))
        if "candles" in s.stream_channels:
            subs = [a for tf in st.timeframes for a in conn_args(candle_channel(Timeframe(tf)), st.instruments)]
            specs.append(("business", s.stream_business_url, subs))
            self._series = [(i, tf) for i in st.instruments for tf in st.timeframes]
        for name, url, subs in specs:
            keys = {(a["channel"], a["instId"]) for a in subs}
            self._sub_sets[name] = keys
            st.requested_subscriptions |= keys
            st.connections[name] = ConnectionState(name=name, url_host="")
            self._managers[name] = ConnectionManager(
                name=name,
                url=url,
                subscriptions=subs,
                on_message=self._on_message,
                state=st.connections[name],
                connect=self._connect,
                on_connected=self._on_connected,
                on_disconnected=self._on_disconnected,
                connect_timeout=s.stream_connect_timeout_seconds,
                heartbeat_seconds=s.stream_heartbeat_seconds,
                backoff=Backoff(s.stream_reconnect_base_seconds, s.stream_reconnect_max_seconds),
                stable_after_seconds=s.stream_stable_after_seconds,
                clock=self._clock,
                sleep=self._sleep_override,
            )
        tasks = [asyncio.create_task(m.run(), name=f"ws-{n}") for n, m in self._managers.items()]
        tasks.append(asyncio.create_task(self._flusher(), name="stream-flusher"))
        if self._series:
            tasks.append(asyncio.create_task(self._recovery_worker(), name="stream-recovery"))
        return tasks

    async def _shutdown(self, tasks: list[asyncio.Task], leader: bool) -> None:
        logger.info("Stream shutting down")
        if leader:
            self.state.state = "stopping"
        for manager in self._managers.values():
            manager.request_stop()
        self._stop.set()
        self._recovery_event.set()  # wake the recovery worker so it can exit
        for t in tasks:
            if not t.done():
                # Connection managers close their sockets in `finally`; give them a moment.
                try:
                    await asyncio.wait_for(asyncio.shield(t), timeout=10)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                    t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if leader:
            self.state.state = "stopped"
            await self._flush()
        await asyncio.to_thread(self._lock.release)

    # -------------------------------------------------------------- hooks

    async def _on_connected(self, name: str) -> None:
        now = self._clock()
        last = self.state.last_disconnect
        if last and last.get("connection") == name and last.get("to") is None:
            last["to"] = iso(now)
            last["duration_seconds"] = round((now - datetime.fromisoformat(last["from"].replace("Z", "+00:00"))).total_seconds(), 1)
        if name == "business" and self._s.stream_recover_on_connect:
            self._queue_recovery(self._series)

    async def _on_disconnected(self, name: str) -> None:
        self.state.acked_subscriptions -= self._sub_sets.get(name, set())
        if not self._stop.is_set():
            self.state.last_disconnect = {"connection": name, "from": iso(self._clock()), "to": None}

    async def _on_message(self, name: str, raw: str | bytes) -> None:
        st = self.state
        st.count("messages")
        try:
            messages = parse_message(raw)
        except MessageError as exc:
            st.count("malformed")
            self._malformed_logged += 1
            if self._malformed_logged <= 5 or self._malformed_logged % 100 == 0:
                logger.warning("[%s] dropped malformed frame (%s): %.120r", name, exc, raw)
            return
        st.last_message_at = self._clock()
        for msg in messages:
            if isinstance(msg, TickerUpdate):
                self.processor.handle_ticker(msg.ticker)
            elif isinstance(msg, CandleUpdate):
                await self.processor.handle_candle(msg.candle)
            elif isinstance(msg, SubscribeAck):
                st.acked_subscriptions.add((msg.channel, msg.inst_id))
            elif isinstance(msg, ErrorEvent):
                match = _ERR_ARG.search(msg.message)
                key = f"{match['channel']}/{match['inst']}" if match else f"{name}/unknown"
                st.failed_subscriptions[key] = msg.code
                logger.error("[%s] OKX error event code=%s msg=%.150s", name, msg.code, msg.message)
            elif isinstance(msg, Notice):
                st.count("service_notices")
                logger.warning("[%s] OKX notice code=%s: %.150s", name, msg.code, msg.message)
                if msg.code == "64008":  # connection will be closed for a service upgrade
                    raise ReconnectRequested("service_upgrade")

    # ------------------------------------------------------------ recovery

    def _on_gap(self, symbol: str, timeframe: Timeframe) -> None:
        self._queue_recovery([(symbol, timeframe.value)])

    def _queue_recovery(self, series) -> None:
        self._pending.update(series)
        self.state.recovery["pending"] = len(self._pending)
        self._recovery_event.set()

    async def _recovery_worker(self) -> None:
        backoff = Backoff(self._s.stream_recovery_retry_seconds, self._s.stream_recovery_retry_seconds * 8)
        rec = self.state.recovery
        while not self._stop.is_set():
            await self._recovery_event.wait()
            self._recovery_event.clear()
            if self._stop.is_set():
                return
            batch, self._pending = sorted(self._pending), set()
            rec.update(pending=0, running=True)
            recovered, failed, last_error = 0, [], None
            for symbol, tf in batch:
                if self._stop.is_set():
                    break
                try:
                    report = await asyncio.to_thread(
                        self._market.recover_recent, symbol, Timeframe(tf), self._s.stream_recovery_max_candles
                    )
                    recovered += report.inserted
                except ExchangeError as exc:
                    failed.append((symbol, tf))
                    last_error = exc.category.value
                    logger.error("REST recovery failed for %s %s: %s", symbol, tf, last_error)
                except Exception as exc:  # noqa: BLE001
                    failed.append((symbol, tf))
                    last_error = f"unexpected:{type(exc).__name__}"
                    logger.exception("REST recovery crashed for %s %s", symbol, tf)
            rec.update(
                runs=rec["runs"] + 1,
                running=False,
                last_run_at=iso(self._clock()),
                last_result={"series": len(batch), "recovered_candles": recovered, "failed": len(failed)},
                last_error=last_error,
                recovered_candles_total=rec["recovered_candles_total"] + recovered,
            )
            if failed:
                await self._wait(backoff.next_delay())
                self._queue_recovery(failed)
            else:
                backoff.reset()

    # ------------------------------------------------------------ snapshot

    def _write_snapshot(self, seq: int, payload: dict[str, Any], now: datetime) -> None:
        """Runs in a worker thread. Writes are serialized and a stale snapshot never overwrites a
        newer one (a cancelled flush may still be in flight when the final 'stopped' one is saved)."""
        with self._snapshot_lock:
            if seq < self._snapshot_written:
                return
            self._snapshots.save(EXCHANGE, payload, now)
            self._snapshot_written = seq

    async def _flush(self) -> None:
        now = self._clock()
        self._snapshot_seq += 1
        seq, payload = self._snapshot_seq, self.state.snapshot(now)
        try:
            await asyncio.to_thread(self._write_snapshot, seq, payload, now)
        except Exception as exc:  # noqa: BLE001
            logger.error("Writing the stream snapshot failed: %s", type(exc).__name__)

    async def _flusher(self) -> None:
        while not self._stop.is_set():
            await self._flush()
            if not await asyncio.to_thread(self._lock.still_held):
                self.fatal_error = "lock_lost"
                logger.error("Single-instance lock lost; stopping to avoid duplicate streams")
                self._stop.set()
                return
            await self._wait(self._s.stream_snapshot_interval_seconds)


def create_stream_service(settings: Settings, engine: Engine) -> StreamService:
    """Production wiring: the OKX REST adapter is reused for universe and gap recovery."""
    return StreamService(settings=settings, engine=engine, adapter=OkxSwapAdapter.from_settings(settings))

