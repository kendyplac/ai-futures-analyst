"""Liquidation collector (Stage 7.4): OKX public ``liquidation-orders`` WebSocket -> repository.

What it is - and is not:
* OKX documents that this stream "doesn't represent the total number of liquidations on OKX". It is a
  SAMPLE: never a market total, never complete. While disconnected, events are lost; a reconnect does
  not replay them, and there is no documented historical endpoint, so there is NO backfill.
* Events arrive out of order and sometimes very late (live: ~26 h old events right after
  subscribing). ``event_time`` = the exchange ``ts``; ``available_at`` = when the stream delivered it
  (``received_at``), so a late event is never visible "before we had it" (no lookahead).

Runtime (explicit start only - nothing runs on import, nothing is scheduled, AFA_DERIVATIVES_ENABLED
is required):
* one connection through the Stage 4 ``ConnectionManager`` (subscribe, OKX text ping/pong watchdog,
  reconnect with exponential backoff + jitter, full re-subscription, stop-safe);
* frames are parsed per liquidation (one bad liquidation never discards the others of a frame) and
  kept only for active USDT-margined crypto perpetuals (optionally a symbol subset); others are counted;
* a bounded in-memory buffer is written every ``flush_seconds`` (at most ``batch_max`` rows per atomic
  save) in a worker thread, so the event loop never blocks on the database; when the buffer is full,
  further events are dropped, counted, and the coverage interval is closed (``buffer_overflow``) - the
  data loss is visible, memory never grows without bound;
* coverage: an interval opens when OKX acknowledges the subscription, moves forward with every frame
  (data or pong) and closes on disconnect / stop / overflow. Gaps between intervals are gaps;
* stop: ``request_stop()``, a ``CancelToken``, ``duration_seconds``, the circuit breaker (consecutive
  failed connects, consecutive database errors) or a fatal subscription error. On stop the buffer is
  flushed (received events are not lost) and the open interval is closed.
* duplicates: the natural key (exchange, symbol, ts, liquidated side, sz, bkPx) - OKX sends no id.
  A re-delivered event is a duplicate; two genuinely distinct liquidations with identical key fields
  would be stored once (documented limitation).
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import DerivativeLiquidation
from app.database.types import ExactDecimal, fit_decimal
from app.derivatives.collecting import check_enabled, eligible_usdt_perpetual
from app.derivatives.models import CoverageInterval, LiquidationRecord, Timing, TimingError
from app.derivatives.repository import DerivativesRepository, SaveResult
from app.derivatives.units import ContractSize, UnitError, contracts, price
from app.market_data.cancellation import CancelToken
from app.market_data.models import ContractInfo, LiquidationEvent
from app.market_data.okx_liquidations import SOURCE, MessageError, parse_frame, subscription
from app.market_data.stream.backoff import Backoff
from app.market_data.stream.connection import ConnectFn, ConnectionManager, ReconnectRequested, default_connect
from app.market_data.stream.state import ConnectionState

logger = logging.getLogger(__name__)

DATASET = "liquidations"
SCOPE = "SWAP"  # coverage scope: the whole SWAP liquidation stream
LATE_AFTER = timedelta(seconds=60)  # received this long after ts: reported as delivered late
_FATAL_SUBSCRIBE_CODES = {"60012", "60018"}  # illegal request / unknown channel argument: retrying cannot help


@dataclass
class LiquidationRunReport:
    started_at: datetime
    ended_at: datetime | None = None
    stop_reason: str | None = None
    error: str | None = None
    instruments_eligible: int = 0
    connect_attempts: int = 0
    reconnects: int = 0
    subscriptions_acked: int = 0
    frames: int = 0
    pongs: int = 0
    malformed_frames: int = 0
    events_received: int = 0  # valid liquidations parsed from the stream
    events_buffered: int = 0  # of those, kept for storage
    events_rejected: dict[str, int] = field(default_factory=dict)  # reason -> count
    skipped_instruments: dict[str, int] = field(default_factory=dict)  # not eligible / not selected -> count
    late_events: int = 0  # delivered more than LATE_AFTER after their ts
    dropped_buffer_full: int = 0
    events_unsavable: int = 0  # buffered, but the repository rejected them even on their own (never stored)
    inserted: int = 0
    duplicates: int = 0
    conflicts: int = 0
    unsaved: int = 0  # still buffered when the run ended because the database kept failing
    database_errors: int = 0
    coverage_intervals: int = 0
    last_connection_error: str | None = None
    limitations: str = ("sample of OKX's public liquidation stream; not all liquidations; events are lost while "
                        "disconnected and not replayed; no historical backfill")


class LiquidationCollector:
    def __init__(self, settings: Settings, repository: DerivativesRepository, adapter: Any, *,
                 connect: ConnectFn = default_connect, symbols: Iterable[str] | None = None,
                 flush_seconds: float = 2.0, batch_max: int = 500, buffer_max: int = 5000,
                 max_connect_failures: int = 10, lock: Any = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 sleep: Callable[[float], Awaitable[None]] | None = None) -> None:
        if flush_seconds <= 0 or batch_max < 1 or buffer_max < batch_max or max_connect_failures < 1:
            raise ValueError("need flush_seconds > 0, 1 <= batch_max <= buffer_max, max_connect_failures >= 1")
        self._s = settings
        self._repo = repository
        self._adapter = adapter
        self._connect = connect
        self._wanted = {s.strip().upper() for s in (symbols or []) if s and s.strip()} or None
        self._flush_seconds, self._batch_max, self._buffer_max = flush_seconds, batch_max, buffer_max
        self._max_connect_failures = max_connect_failures
        self._lock = lock
        self._clock = clock
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._buffer: list[LiquidationRecord] = []
        self._db_lock = asyncio.Lock()
        self._contracts: dict[str, ContractInfo] = {}
        self._interval: CoverageInterval | None = None  # the open coverage interval
        self._overflowed = False
        self._subscribed = False  # OKX acknowledged the subscription on the current connection
        self._attempts_since_ack = 0  # connects since the last acknowledged subscription (circuit breaker)
        self._db_failures: dict[str, int] = {}  # consecutive failures per kind of write
        self.manager: ConnectionManager | None = None
        self.report: LiquidationRunReport | None = None

    # ------------------------------------------------------------ control

    def request_stop(self, reason: str = "stop_requested") -> None:
        if self.report is not None and self.report.stop_reason is None:
            self.report.stop_reason = reason
        self._stop.set()
        if self.manager is not None:
            self.manager.request_stop()

    async def run(self, *, duration_seconds: float | None = None, token: CancelToken | None = None) -> LiquidationRunReport:
        check_enabled(self._s)
        if duration_seconds is not None and duration_seconds <= 0:
            raise ValueError("duration_seconds must be > 0")
        report = self.report = LiquidationRunReport(started_at=self._clock())
        if self._lock is not None and not self._lock.try_acquire():
            report.error = "another liquidation collector is running (single-instance lock held)"
            report.ended_at = self._clock()
            return report
        try:
            try:
                contracts_list = await asyncio.to_thread(self._adapter.list_contracts)
            except Exception as exc:  # noqa: BLE001 - reported, nothing is collected without instrument data
                report.error = f"instrument list unavailable ({type(exc).__name__})"
                return report
            self._contracts = {c.symbol: c for c in contracts_list if eligible_usdt_perpetual(c)}
            report.instruments_eligible = len(self._contracts)
            unknown = sorted(self._wanted - set(self._contracts)) if self._wanted else []
            if unknown:
                report.error = f"not active USDT-margined crypto perpetuals: {unknown[:10]}"
                return report
            await self._collect(report, duration_seconds, token)
        finally:
            if self._lock is not None:
                self._lock.release()
            report.ended_at = self._clock()
        return report

    # ------------------------------------------------------------ internals

    async def _collect(self, report: LiquidationRunReport, duration: float | None, token: CancelToken | None) -> None:
        s = self._s
        self.manager = ConnectionManager(
            name="liquidations", url=s.stream_public_url, subscriptions=[subscription("SWAP")],
            on_message=self._on_message, state=ConnectionState(name="liquidations", url_host=""),
            connect=self._counted_connect, on_disconnected=self._on_disconnected,
            connect_timeout=s.stream_connect_timeout_seconds, heartbeat_seconds=s.stream_heartbeat_seconds,
            backoff=Backoff(s.stream_reconnect_base_seconds, s.stream_reconnect_max_seconds),
            stable_after_seconds=s.stream_stable_after_seconds, clock=self._clock, sleep=self._sleep)
        if self._stop.is_set():
            self.manager.request_stop()
        conn = asyncio.ensure_future(self.manager.run())
        flusher = asyncio.ensure_future(self._flush_loop())
        watcher = asyncio.ensure_future(self._watch(duration, token))
        try:
            await asyncio.wait({conn, watcher, flusher}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.request_stop(report.stop_reason or "stopped")
            for task in (watcher, flusher):
                task.cancel()
            await asyncio.gather(watcher, flusher, return_exceptions=True)
            await asyncio.gather(conn, return_exceptions=True)
            st = self.manager.state
            report.connect_attempts, report.reconnects = st.connect_attempts, st.reconnects
            report.last_connection_error = st.last_error
            await self._close_interval(report.stop_reason or "stopped")
            await self._drain()
            report.unsaved = len(self._buffer)

    async def _watch(self, duration: float | None, token: CancelToken | None) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration if duration is not None else None
        while not self._stop.is_set():
            if token is not None and token.is_cancelled():
                self.request_stop(f"cancelled({token.reason or 'cancelled'})")
                return
            if deadline is not None and loop.time() >= deadline:
                self.request_stop("duration_elapsed")
                return
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=0.2)
            except asyncio.TimeoutError:
                pass

    async def _on_message(self, _name: str, raw: str | bytes) -> None:
        report = self.report
        report.frames += 1
        now = self._clock()
        try:
            frame = parse_frame(raw)
        except MessageError as exc:
            report.malformed_frames += 1
            logger.debug("malformed liquidation frame: %s", exc)
            return
        if frame.kind == "subscribed":
            report.subscriptions_acked += 1
            self._subscribed = True
            self._attempts_since_ack = 0
            if self._interval is None and not self._overflowed:
                self._interval = CoverageInterval("okx", DATASET, SCOPE, SOURCE, now, now)
                report.coverage_intervals += 1
            return
        if frame.kind == "error":
            report.events_rejected[f"okx_error({frame.code})"] = report.events_rejected.get(f"okx_error({frame.code})", 0) + 1
            if frame.code in _FATAL_SUBSCRIBE_CODES:
                report.error = f"subscription rejected by OKX (code {frame.code}): {frame.message}"
                self.request_stop("subscription_rejected")
            return
        if frame.kind == "notice":
            raise ReconnectRequested(f"okx_notice({frame.code})")
        if frame.kind == "pong":
            report.pongs += 1
        self._touch(now)
        for _label, reason in frame.rejected:
            report.events_rejected[reason] = report.events_rejected.get(reason, 0) + 1
        for event in frame.events:
            report.events_received += 1
            self._accept(event, now, report)

    def _accept(self, event: LiquidationEvent, received: datetime, report: LiquidationRunReport) -> None:
        info = self._contracts.get(event.symbol)
        if info is None or (self._wanted is not None and event.symbol not in self._wanted):
            reason = "not_selected" if info is not None else "not_eligible_or_unknown"
            report.skipped_instruments[reason] = report.skipped_instruments.get(reason, 0) + 1
            return
        try:
            record = liquidation_record(event, received, info)
        except (TimingError, UnitError, ValueError, TypeError, ArithmeticError) as exc:
            reason = f"invalid: {str(exc)[:80]}"
            report.events_rejected[reason] = report.events_rejected.get(reason, 0) + 1
            return
        if received - event.ts > LATE_AFTER:
            report.late_events += 1
        if len(self._buffer) >= self._buffer_max:
            report.dropped_buffer_full += 1
            if not self._overflowed:  # data is being lost: coverage must not claim this period
                self._overflowed = True
                asyncio.ensure_future(self._close_interval("buffer_overflow"))
            return
        self._buffer.append(record)
        report.events_buffered += 1

    def _touch(self, now: datetime) -> None:
        if self._interval is not None and now > self._interval.last_seen_at:
            iv = self._interval
            self._interval = CoverageInterval(iv.exchange, iv.dataset, iv.scope, iv.source, iv.started_at, now)

    async def _counted_connect(self, url: str, timeout: float) -> Any:
        """Circuit breaker: at most ``max_connect_failures`` connects in a row without an acknowledged
        subscription (failed connects, or connections dropped before OKX confirmed)."""
        if self._attempts_since_ack >= self._max_connect_failures:
            self.request_stop(f"circuit_open({self._max_connect_failures} connects without a subscription, "
                              f"last: {self.manager.state.last_error})")
            raise ConnectionError("circuit open")
        self._attempts_since_ack += 1
        return await self._connect(url, timeout)

    async def _on_disconnected(self, _name: str) -> None:
        self._subscribed = False
        if self._stop.is_set():  # a requested stop, not a connection problem
            reason = (self.report.stop_reason if self.report else None) or "stopped"
        else:
            reason = self.manager.state.last_error or "disconnected"
        await self._close_interval(reason)

    async def _close_interval(self, reason: str) -> None:
        iv, self._interval = self._interval, None
        if iv is None:
            return
        closed = CoverageInterval(iv.exchange, iv.dataset, iv.scope, iv.source, iv.started_at, iv.last_seen_at,
                                  iv.last_seen_at, reason[:64])
        await self._write(lambda: self._repo.save_coverage(closed), "coverage")

    async def _flush_loop(self) -> None:
        """Periodic flush. A crash here must never be silent: it stops the run with a clear reason (the
        drain on stop then still tries to save what is buffered)."""
        try:
            while True:
                await asyncio.sleep(self._flush_seconds)
                await self._flush_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported, then the run stops
            logger.error("liquidation flusher crashed (%s)", type(exc).__name__)
            if self.report is not None and self.report.error is None:
                self.report.error = f"flusher crashed ({type(exc).__name__}); stopping"
            self.request_stop(f"flusher_failed({type(exc).__name__})")

    async def _flush_once(self) -> None:
        report = self.report
        batch = self._buffer[: self._batch_max]
        if batch:
            outcome = await self._write(lambda: self._save_isolating(batch), "events")
            if outcome is not None:
                result, bad = outcome
                del self._buffer[: len(batch)]
                report.inserted += result.inserted
                report.duplicates += result.skipped_duplicates
                report.conflicts += result.conflicts
                for name in bad:  # these events can never be stored: counted, not retried forever
                    report.events_unsavable += 1
                    report.events_rejected[f"unsavable: {name}"] = report.events_rejected.get(f"unsavable: {name}", 0) + 1
        if self._overflowed and len(self._buffer) < self._buffer_max // 2 and not self._stop.is_set() and self._subscribed:
            self._overflowed = False  # memory available again: a new interval starts with the next frame
            now = self._clock()
            self._interval = CoverageInterval("okx", DATASET, SCOPE, SOURCE, now, now)
            report.coverage_intervals += 1
        iv = self._interval
        if iv is not None:
            await self._write(lambda: self._repo.save_coverage(iv), "coverage")

    def _save_isolating(self, batch: list[LiquidationRecord]) -> tuple[SaveResult, list[str]]:
        """Runs in the worker thread. One atomic save of the batch; if the repository rejects it for a
        data reason (anything but a database error), the records are saved one by one so the valid ones
        are stored and only the unsavable ones are dropped (their exception type names are returned).
        Database errors propagate unchanged: nothing was written and the batch is retried."""
        try:
            return self._repo.save(batch), []
        except SQLAlchemyError:
            raise
        except Exception:  # noqa: BLE001 - some record in the batch is bad: isolate it
            pass
        totals = {f.name: 0 for f in fields(SaveResult)}
        bad: list[str] = []
        for record in batch:
            try:
                one = self._repo.save([record])
            except SQLAlchemyError:
                raise
            except Exception as exc:  # noqa: BLE001
                bad.append(type(exc).__name__)
                continue
            for name in totals:
                totals[name] += getattr(one, name)
        return SaveResult(**totals), bad

    async def _drain(self) -> None:
        """Final flush on stop: write everything received. Bounded: it gives up after a few rounds without
        progress, and nothing raised here can abort the shutdown; what is left is reported as ``unsaved``."""
        for _ in range(max(1, self._s.derivatives_max_consecutive_failures)):
            while self._buffer:
                before = len(self._buffer)
                try:
                    await self._flush_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - shutdown must finish and report
                    logger.error("liquidation drain failed (%s)", type(exc).__name__)
                    if self.report.error is None:
                        self.report.error = f"final flush failed ({type(exc).__name__}); events left unsaved"
                    return
                if len(self._buffer) == before:
                    break
            if not self._buffer:
                return

    async def _write(self, fn: Callable[[], Any], kind: str) -> Any:
        """Database work in a worker thread (never blocks the event loop), one at a time. Consecutive
        failures are counted per kind (events / coverage): N in a row stop the run (circuit breaker)."""
        async with self._db_lock:
            try:
                result = await asyncio.to_thread(fn)
            except Exception as exc:  # noqa: BLE001 - database errors; anything unexpected is counted the same way
                self._db_failures[kind] = self._db_failures.get(kind, 0) + 1
                self.report.database_errors += 1
                logger.warning("liquidation storage failed (%s, %s)", kind, type(exc).__name__)
                if self._db_failures[kind] >= self._s.derivatives_max_consecutive_failures and not self._stop.is_set():
                    self.request_stop(f"database_error({type(exc).__name__})")
                return None
            self._db_failures[kind] = 0
            return result


# ------------------------------------------------------------------ record builder


_COLS = DerivativeLiquidation.__table__.c


def liquidation_record(event: LiquidationEvent, received_at: datetime, info: ContractInfo) -> LiquidationRecord:
    """Validated record: size in contracts and bkPx exactly as published; the coin size is derived
    exactly from the live contract size when ctVal / ctMult / ctValCcy are known (else left empty);
    available from when it was received (late deliveries never leak into earlier as_of reads)."""
    for name, value in (("size_contracts", event.size), ("bankruptcy_price", event.bankruptcy_price),
                        ("bankruptcy_loss", event.bankruptcy_loss)):
        if value is not None:
            typ = _COLS[name].type
            try:
                fit_decimal(value, typ.precision, typ.scale)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{name}: {exc}") from None
    try:
        size = ContractSize.from_contract_info(info)
    except UnitError:
        size = None
    timing = Timing(event_time=event.ts, available_at=max(event.ts, received_at), received_at=received_at)
    record = LiquidationRecord(
        event.exchange, event.symbol, event.source, timing, liquidated_side=event.liquidated_side,
        size=contracts(event.size), bankruptcy_price=price(event.bankruptcy_price, info.quote_asset, info.base_asset),
        contract_size=size, pos_side=event.pos_side, order_side=event.side, bankruptcy_loss=event.bankruptcy_loss)
    # Validate EVERY stored number now, including the derived size_coin / contract_value: the repository
    # rejects a whole batch if one value does not fit exactly, so a bad event must not reach the buffer.
    row = record.to_row()
    for column in _COLS:
        if isinstance(column.type, ExactDecimal) and row.get(column.name) is not None:
            try:
                fit_decimal(row[column.name], column.type.precision, column.type.scale)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{column.name}: {exc}") from None
    return record


# ------------------------------------------------------------------ read side (API / CLI)


def liquidation_view(repo: DerivativesRepository, settings: Settings, *, exchange: str, symbol: str, as_of: datetime,
                     start: datetime, end: datetime | None = None, limit: int = 200, bucket_seconds: int = 3600,
                     side: str | None = None) -> dict[str, Any]:
    """Stored liquidations of one instrument in [start, end) as known at ``as_of``, analytics and the
    stream's coverage / freshness for that window. Reads the database only."""
    from app.derivatives.liquidations_analytics import LIMITATIONS, analyze

    end = min(end or as_of, as_of)  # nothing after as_of is known at as_of
    if end <= start:
        raise ValueError("the window must end after it starts (and start before as_of)")
    filters = {"liquidated_side": side} if side else None
    rows = repo.query(DATASET, exchange=exchange, symbol=symbol, as_of=as_of, start=start, end=end, filters=filters)
    health, intervals = stream_health(repo, settings, exchange=exchange, as_of=as_of, start=start, end=end)
    return {
        "exchange": exchange, "symbol": symbol, "source": SOURCE, "as_of": as_of, "start": start, "end": end,
        "side": side, **health,
        "analytics": analyze(rows, intervals, start=start, end=end, bucket_seconds=bucket_seconds),
        "rows": [{"event_time": r.event_time, "received_at": r.received_at, "available_at": r.available_at,
                  "liquidated_side": r.liquidated_side, "order_side": r.order_side, "pos_side": r.pos_side,
                  "size_contracts": r.size_contracts, "size_coin": r.size_coin, "size_coin_ccy": r.size_coin_ccy,
                  "contract_value": r.contract_value, "contract_value_ccy": r.contract_value_ccy,
                  "bankruptcy_price": r.bankruptcy_price, "price_ccy": r.price_ccy,
                  "bankruptcy_loss": r.bankruptcy_loss, "source": r.source} for r in rows[-limit:]],
        "limitations": LIMITATIONS,
        "meaning": "a sample of liquidations published by OKX; not all liquidations, not a signal, not a forecast",
    }


def stream_health(repo: DerivativesRepository, settings: Settings, *, exchange: str, as_of: datetime, start: datetime,
                  end: datetime) -> tuple[dict[str, Any], list[CoverageInterval]]:
    """Freshness (= liveness of the stream: its last frame, not the last liquidation) and coverage of
    [start, min(end, as_of)), as known at as_of."""
    from app.derivatives.freshness import Metric, assess, coverage_fraction, max_age_seconds
    from app.derivatives.liquidations_analytics import coverage_summary

    intervals = repo.coverage(exchange=exchange, dataset=DATASET, scope=SCOPE, start=start, end=end, as_of=as_of)
    frac = coverage_fraction(intervals, start, end, as_of)
    # the stream's last sign of life, also when it ended before the window (-> STALE, not NO_DATA)
    lookback = min(start, as_of - timedelta(days=settings.derivatives_history_max_days))
    recent = repo.coverage(exchange=exchange, dataset=DATASET, scope=SCOPE, start=lookback, end=as_of, as_of=as_of)
    seen = max((iv.covered_until for iv in recent), default=None)
    fresh = assess(as_of=as_of, max_age_seconds=max_age_seconds(settings, Metric.LIQUIDATIONS), latest_event_time=seen,
                   coverage=frac, min_coverage=settings.derivatives_liquidations_min_coverage)
    return ({"freshness": {**fresh.as_dict(), "basis": "liveness of the stream (last frame), not the last liquidation"},
             "coverage": coverage_summary(intervals, start, end, as_of)}, intervals)


def instrument_counts(engine: Any, *, exchange: str, as_of: datetime, start: datetime, end: datetime,
                      limit: int = 20) -> list[dict[str, Any]]:
    """Events per instrument and liquidated side in [start, end) known at as_of. Counts only: sizes of
    different contracts are different units and are never added up across instruments."""
    m = DerivativeLiquidation
    end = min(end, as_of)
    stmt = (select(m.symbol, m.liquidated_side, func.count()).where(
        m.exchange == exchange, m.available_at <= as_of, m.slot_time >= start, m.slot_time < end)
        .group_by(m.symbol, m.liquidated_side))
    counts: dict[str, Counter] = {}
    with Session(engine) as session:
        for symbol, side, n in session.execute(stmt):
            counts.setdefault(symbol, Counter())[side] += n
    ranked = sorted(counts.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))[:limit]
    return [{"symbol": s, "events": sum(c.values()), "long_liquidations": c["long"], "short_liquidations": c["short"]}
            for s, c in ranked]
