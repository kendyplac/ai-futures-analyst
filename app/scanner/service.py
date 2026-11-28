"""Scan orchestration: universe -> filters -> per-instrument analysis (Stage 5) -> conditions -> ranking.

Resource rules
--------------
* Every scan owns a ``ThreadPoolExecutor(max_workers=max_concurrency)``: that is a hard upper bound
  on analysis threads. ``max_concurrency`` asyncio workers feed it; a worker submits the next
  instrument only after its previous thread has really finished (also after a timeout).
* Cancellation is cooperative: each instrument runs under a ``CancelToken`` (child of the scan
  token). The thread checks it between stages, before every REST attempt, after every response
  and while sleeping between retries (``app.market_data.cancellation``). Python cannot kill a
  thread or interrupt an in-flight httpx request; such a request ends within its network timeout.
* Instrument timeout -> the instrument's token is cancelled, an ERROR result is recorded, the late
  result of the thread is discarded. Scan timeout / user cancel / lost advisory lock -> the scan
  token is cancelled; workers stop taking instruments.
* The single-scan guards (in-process busy flag + PostgreSQL advisory lock, in-process only on
  SQLite) are released only after the scan's executor has shut down, i.e. after every thread of
  that scan has finished. A new scan can therefore never overlap with threads of an old one.
* Stored candles are analysed first. REST is used only to fill missing/stale series, at most
  ``max_fill_series`` per scan, through the existing (thread-safe, rate-limited, retrying)
  exchange adapter. A regional block / IP ban, or ``fill_max_consecutive_failures`` failed fills
  in a row (circuit breaker), stop further filling for the scan; analysis of stored data goes on.
* While a scan runs, the advisory lock connection is checked every ``lock_check_seconds``; if it
  is lost the scan stops (no further REST fills) and is recorded as failed. Between the loss and
  its detection (at most one check interval) another process could already start a scan: the
  check narrows that window, it does not close it.
* No WebSocket subscriptions are opened by the scanner. Manual runs have a cooldown.
"""

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeVar

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.database.models import ScannerRun
from app.market_data.cancellation import CancelToken, OperationCancelled, cancellation_scope, raise_if_cancelled
from app.market_data.errors import FATAL_FOR_RUN, ExchangeError, FailureCategory
from app.market_data.exchange import ExchangeAdapter
from app.market_data.repository import CandleRepository
from app.market_data.service import MarketDataService
from app.market_data.stream.lock import SingleInstanceLock
from app.market_data.timeframes import Timeframe
from app.scanner.conditions import VOLATILITY_CHANGE_LOOKBACK, derive_conditions
from app.scanner.ranking import score_instrument
from app.scanner.universe import Instrument, RefreshCooldownError, UniverseService, UniverseSnapshot
from app.technical_analysis import indicators as ind
from app.technical_analysis.engine import DISCLAIMER, analyze_series
from app.technical_analysis.mtf import compare_timeframes
from app.technical_analysis.series import build_series

logger = logging.getLogger(__name__)

T = TypeVar("T")

PARAM_FIELDS = (
    "timeframes", "primary_timeframe", "candles", "min_candles", "max_staleness_bars", "min_quote_volume_24h",
    "min_atr_percent", "max_atr_percent", "allowed_conditions", "include_symbols", "exclude_symbols",
    "max_symbols", "fill_missing", "max_fill_series", "fill_candles", "weights",
)

# Why a scan stopped early (CancelToken reasons). None = it ran to the end.
STOP_USER = "cancelled_by_user"
STOP_SCAN_TIMEOUT = "scan_timeout"
STOP_LOCK_LOST = "advisory_lock_lost"
STOP_TASK_CANCELLED = "task_cancelled"  # the asyncio task was cancelled (e.g. application shutdown)
STOP_CLEANUP = "scan_finished"  # set after the scan ends so that nothing of it can keep running
STOP_INSTRUMENT_TIMEOUT = "instrument_timeout"

WAIT_LOG_SECONDS = 30.0  # log while waiting this long for threads that are still finishing


class ScanBusyError(Exception):
    """A scan for this exchange is already running (here or in another process)."""


class ScanCooldownError(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def scan_params(settings: Settings, **overrides: Any) -> dict[str, Any]:
    """Validated scan parameters: settings defaults + request overrides, validated by Settings itself."""
    unknown = set(overrides) - set(PARAM_FIELDS)
    if unknown:
        raise ValueError(f"unknown scan parameters: {sorted(unknown)}")
    data = settings.model_dump()
    data.update({f"scanner_{k}": v for k, v in overrides.items() if v is not None})
    checked = Settings(_env_file=None, **data)  # raises pydantic.ValidationError on bad values
    return {k: getattr(checked, f"scanner_{k}") for k in PARAM_FIELDS}


def manual_scan_params(settings: Settings, **overrides: Any) -> dict[str, Any]:
    """scan_params for an API request: the request may narrow, never widen, the configured cost limits."""
    p = scan_params(settings, **overrides)
    problems = []
    if p["max_symbols"] > settings.scanner_max_symbols:
        problems.append(f"max_symbols {p['max_symbols']} > configured AFA_SCANNER_MAX_SYMBOLS={settings.scanner_max_symbols}")
    if p["max_fill_series"] > settings.scanner_max_fill_series:
        problems.append(f"max_fill_series {p['max_fill_series']} > configured "
                        f"AFA_SCANNER_MAX_FILL_SERIES={settings.scanner_max_fill_series}")
    if p["fill_missing"] and not settings.scanner_fill_missing:
        problems.append("fill_missing cannot be enabled: AFA_SCANNER_FILL_MISSING is false")
    if len(p["timeframes"]) > len(settings.scanner_timeframes):
        problems.append(f"{len(p['timeframes'])} timeframes > {len(settings.scanner_timeframes)} configured "
                        "(AFA_SCANNER_TIMEFRAMES)")
    if problems:
        raise ValueError("manual scans can only lower the configured limits: " + "; ".join(problems))
    return p


class _Budget:
    """REST-fill budget for one scan, with a circuit breaker.

    Stops all further fills on a fatal error (regional block, IP ban), after
    ``max_consecutive_failures`` failed fills in a row (any exchange error: timeouts, 5xx,
    rate limits, ...), or when the scan is stopped. A successful fill resets the counter.
    """

    def __init__(self, limit: int, max_consecutive_failures: int = 3) -> None:
        self._left, self._lock = limit, threading.Lock()
        self._max_failures = max_consecutive_failures
        self.used = 0
        self.failures = 0
        self.consecutive_failures = 0
        self.blocked: str | None = None  # why filling stopped for the rest of the scan

    def take(self) -> bool:
        with self._lock:
            if self.blocked or self._left <= 0:
                return False
            self._left -= 1
            self.used += 1
            return True

    def success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0

    def failure(self, category: FailureCategory) -> None:
        with self._lock:
            self.failures += 1
            self.consecutive_failures += 1
            if self.blocked:
                return
            if category in FATAL_FOR_RUN:
                self.blocked = category.value
            elif self.consecutive_failures >= self._max_failures:
                self.blocked = f"circuit_open({self.consecutive_failures} consecutive fill failures, last: {category.value})"
                logger.warning("Scanner REST fills stopped: %s", self.blocked)

    def block(self, reason: str) -> None:
        with self._lock:
            if not self.blocked:
                self.blocked = reason


class _HttpCounter:
    """Counts HTTP requests sent by the adapter's httpx client (event hook)."""

    def __init__(self, adapter: Any) -> None:
        self.count = 0
        self._lock = threading.Lock()
        client = getattr(adapter, "_client", None)
        hooks = getattr(client, "event_hooks", None)
        self.available = hooks is not None
        if hooks is not None:
            existing = list(hooks.get("request", []))
            hooks["request"] = [*existing, self._hook]

    def _hook(self, request: Any) -> None:
        with self._lock:
            self.count += 1


class ScanRunRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def create(self, exchange: str, params: dict[str, Any], started_at: datetime) -> int:
        with self._sessions() as s:
            run = ScannerRun(exchange=exchange, status="running", started_at=started_at, params=params,
                             progress={"total": 0, "done": 0})
            s.add(run)
            s.commit()
            return run.id

    def update(self, run_id: int, **fields: Any) -> None:
        with self._sessions() as s:
            run = s.get(ScannerRun, run_id)
            for k, v in fields.items():
                setattr(run, k, v)
            s.commit()

    def mark_interrupted(self, exchange: str, finished_at: datetime) -> int:
        """Mark 'running' rows of ``exchange`` as failed. Call only while holding the scan lock
        (then no scan of this exchange can be running anywhere); such rows are left by a crash."""
        with self._sessions() as s:
            runs = list(s.scalars(select(ScannerRun).where(ScannerRun.exchange == exchange,
                                                           ScannerRun.status == "running")))
            for run in runs:
                run.status, run.finished_at = "failed", finished_at
                run.error = "interrupted: the process stopped before the scan finished"
            if runs:
                s.commit()
            return len(runs)

    def get(self, run_id: int) -> ScannerRun | None:
        with self._sessions() as s:
            return s.get(ScannerRun, run_id)

    def latest(self, exchange: str, *, completed_only: bool = False) -> ScannerRun | None:
        stmt = select(ScannerRun).where(ScannerRun.exchange == exchange)
        if completed_only:
            stmt = stmt.where(ScannerRun.status.in_(("completed", "cancelled")))
        with self._sessions() as s:
            return s.scalars(stmt.order_by(ScannerRun.id.desc()).limit(1)).first()

    def prune(self, exchange: str, keep: int) -> int:
        with self._sessions() as s:
            ids = list(s.scalars(select(ScannerRun.id).where(ScannerRun.exchange == exchange)
                                 .order_by(ScannerRun.id.desc()).offset(keep)))
            if ids:
                s.execute(delete(ScannerRun).where(ScannerRun.id.in_(ids)))
                s.commit()
            return len(ids)


def _iso(t: Any) -> Any:
    return t.isoformat().replace("+00:00", "Z") if isinstance(t, datetime) else t


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return _iso(obj)


async def _uncancellable(aw: Awaitable[T], what: str) -> tuple[T, bool]:
    """Await ``aw`` to completion even if the calling task is cancelled meanwhile.

    Used for steps that must not be abandoned half-way (thread shutdown, lock acquire/release,
    storing the run). Returns (result, whether a cancellation arrived); ``aw``'s own exception
    propagates. The caller re-raises CancelledError after its cleanup.
    """
    fut = asyncio.ensure_future(aw)
    interrupted = False
    while not fut.done():
        try:
            await asyncio.wait({fut}, timeout=WAIT_LOG_SECONDS)
            if not fut.done():
                logger.warning("Still waiting for %s to finish", what)
        except asyncio.CancelledError:
            interrupted = True
    return fut.result(), interrupted


async def _settle(aw: Awaitable[Any], what: str) -> bool:
    """_uncancellable for cleanup steps: never raises, so later steps (lock release) always run.
    Returns whether a cancellation arrived meanwhile."""
    try:
        return (await _uncancellable(aw, what))[1]
    except asyncio.CancelledError:
        logger.warning("%s was cancelled", what)
        return True
    except Exception as exc:  # noqa: BLE001 - logged; the remaining cleanup must still happen
        logger.error("%s failed: %s", what, type(exc).__name__, exc_info=(type(exc), exc, exc.__traceback__))
        return False


@dataclass(slots=True)
class ScanState:
    status: str = "idle"  # idle | running | cancelling
    run_id: int | None = None
    scan_uid: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    total: int = 0
    done: int = 0
    candidates: int = 0
    preliminary: int = 0
    excluded: int = 0
    errors: int = 0
    last_error: str | None = None


@dataclass(slots=True)
class _ScanContext:
    """Everything that belongs to one scan; nothing of it is shared with the next scan."""

    run_id: int
    token: CancelToken
    executor: ThreadPoolExecutor
    budget: _Budget
    stats: dict[str, Any] = field(default_factory=dict)
    started: bool = False  # set by the first statement of _run_guarded (before any await)


class ScannerService:
    def __init__(self, *, settings: Settings, engine: Engine, adapter: ExchangeAdapter,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 universe: UniverseService | None = None) -> None:
        self._s = settings
        self._engine = engine
        self._adapter = adapter
        self._clock = clock
        self.exchange = adapter.name
        self.universe = universe or UniverseService(
            adapter, settings.scanner_universe_ttl_seconds, clock=clock,
            refresh_cooldown_seconds=settings.scanner_universe_refresh_cooldown_seconds)
        self._candles = CandleRepository(engine)
        self._market = MarketDataService(adapter, self._candles, page_size=settings.klines_page_size, clock=clock)
        self.runs = ScanRunRepository(engine)
        self._lock = SingleInstanceLock(engine, f"afa-scanner-{self.exchange}")
        self._busy = threading.Lock()
        self._ctx: _ScanContext | None = None
        self._last_manual_start = -1e18
        self._task: asyncio.Task | None = None
        self._release_thread: threading.Thread | None = None  # releases guards of a never-started scan
        self._http = _HttpCounter(adapter)
        self.state = ScanState()

    # ------------------------------------------------------------------ control

    def status(self) -> dict[str, Any]:
        st = self.state
        return {"exchange": self.exchange, "status": st.status, "run_id": st.run_id,
                "started_at": st.started_at, "finished_at": st.finished_at,
                "progress": {"total": st.total, "done": st.done, "candidates": st.candidates,
                             "preliminary": st.preliminary, "excluded": st.excluded, "errors": st.errors},
                "last_error": st.last_error}

    def request_cancel(self) -> bool:
        if self.state.status != "running" or self._ctx is None:
            return False
        self.state.status = "cancelling"
        self._ctx.token.cancel(STOP_USER)
        return True

    def _create_task(self, coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task:
        return asyncio.create_task(coro, name=name)

    async def start(self, params: dict[str, Any], *, manual: bool = True, refresh_universe: bool = False) -> int:
        """Begin a background scan and return its run id. Raises ScanBusyError / ScanCooldownError.

        Any failure after the busy flag was taken (lock, run record, task creation, cancellation)
        releases everything that was acquired and re-raises, so the next start can succeed.
        """
        if manual:
            wait = self._s.scanner_min_run_interval_seconds - (time.monotonic() - self._last_manual_start)
            if wait > 0:
                raise ScanCooldownError(wait)
        if not self._busy.acquire(blocking=False):
            raise ScanBusyError("a scan is already running in this process")
        locked, run_id, ctx = False, None, None
        try:
            locked, interrupted = await _uncancellable(asyncio.to_thread(self._lock.try_acquire), "scan lock acquisition")
            if interrupted:
                raise asyncio.CancelledError
            if not locked:
                raise ScanBusyError("a scan is already running in another process")
            started = self._clock()
            # We hold the lock: no scan of this exchange runs anywhere, so 'running' rows are leftovers.
            stale, interrupted = await _uncancellable(
                asyncio.to_thread(self.runs.mark_interrupted, self.exchange, started), "stale run cleanup")
            if stale:
                logger.warning("Marked %d interrupted scan run(s) of %s as failed", stale, self.exchange)
            if interrupted:
                raise asyncio.CancelledError
            run_id, interrupted = await _uncancellable(
                asyncio.to_thread(self.runs.create, self.exchange, _jsonable(params), started), "scan run creation")
            if interrupted:
                raise asyncio.CancelledError
            ctx = _ScanContext(
                run_id=run_id, token=CancelToken(),
                executor=ThreadPoolExecutor(max_workers=self._s.scanner_max_concurrency,
                                            thread_name_prefix=f"afa-scan-{run_id}"),
                budget=_Budget(params["max_fill_series"] if params["fill_missing"] else 0,
                               self._s.scanner_fill_max_consecutive_failures))
            self._ctx = ctx
            self.state = ScanState(status="running", run_id=run_id, scan_uid=uuid.uuid4().hex, started_at=started)
            coro = self._run_guarded(ctx, params, refresh_universe)
            try:
                self._task = self._create_task(coro, name=f"scan-{run_id}")
            except BaseException:
                coro.close()  # never started: no "coroutine was never awaited"
                raise
            # If the task is cancelled before its first step, its body (and its finally) never runs:
            # this callback then releases the guards. Exactly one of the two paths does the cleanup.
            self._task.add_done_callback(lambda task, c=ctx: self._on_task_done(c, task))
        except BaseException as exc:
            await self._abort_start(exc, locked=locked, run_id=run_id, ctx=ctx)
            raise
        if manual:
            self._last_manual_start = time.monotonic()
        return run_id

    async def _abort_start(self, exc: BaseException, *, locked: bool, run_id: int | None,
                           ctx: _ScanContext | None) -> None:
        if not isinstance(exc, ScanBusyError):
            logger.error("Scan start failed (%s); releasing the scan guards", type(exc).__name__)
        try:
            if run_id is not None:
                try:
                    await _uncancellable(asyncio.to_thread(
                        self.runs.update, run_id, status="failed", finished_at=self._clock(),
                        error=f"start failed: {type(exc).__name__}"), "failed-start record")
                except Exception:  # noqa: BLE001 - the original error is re-raised by the caller
                    logger.exception("Could not mark scan run %s as failed", run_id)
            if ctx is not None:
                ctx.executor.shutdown(wait=False, cancel_futures=True)  # nothing was ever submitted
                self.state.status, self.state.finished_at = "idle", self._clock()
            self._ctx = None
            if not isinstance(exc, ScanBusyError):  # "busy" is not an error of this service
                self.state.last_error = f"start failed: {type(exc).__name__}"
            if locked:
                await _settle(asyncio.to_thread(self._lock.release), "scan lock release")
        finally:
            self._busy.release()

    async def run_to_completion(self, params: dict[str, Any], *, refresh_universe: bool = False) -> dict[str, Any]:
        """Start (no cooldown) and wait; returns the stored summary (CLI / tests)."""
        run_id = await self.start(params, manual=False, refresh_universe=refresh_universe)
        await self.wait()
        run = await asyncio.to_thread(self.runs.get, run_id)
        return {"run_id": run_id, "status": run.status, "summary": run.summary, "error": run.error}

    def _on_task_done(self, ctx: _ScanContext, task: asyncio.Task) -> None:
        if ctx.started:
            return  # _run_guarded ran: its own finally did (or does) the cleanup
        logger.warning("Scan %s was cancelled before it started; releasing the scan guards", ctx.run_id)
        # No analysis thread can exist (nothing was ever submitted to the executor). The release
        # involves blocking database calls, so it runs in a short thread instead of the event loop.
        self._release_thread = threading.Thread(target=self._release_unstarted, args=(ctx,),
                                                name=f"afa-scan-{ctx.run_id}-release")
        self._release_thread.start()

    def _release_unstarted(self, ctx: _ScanContext) -> None:
        try:
            try:
                self.runs.update(ctx.run_id, status="failed", finished_at=self._clock(),
                                 error="cancelled before the scan started")
            except Exception:  # noqa: BLE001 - the guards are released regardless
                logger.exception("Could not mark scan run %s as failed", ctx.run_id)
            ctx.executor.shutdown(wait=True, cancel_futures=True)  # empty: returns immediately
            if self._ctx is ctx:
                self._ctx = None
            self.state.status, self.state.finished_at = "idle", self._clock()
            self.state.last_error = "cancelled before the scan started"
            self._lock.release()  # never raises
        finally:
            self._busy.release()

    async def wait(self, *, stop_on_cancel: bool = False) -> None:
        """Wait until the current scan has finished and released its guards.

        Cancelling the waiter never cancels the scan task itself (it is shielded), so the scan's
        guarantees cannot be broken from outside. With ``stop_on_cancel=True`` (application
        shutdown) a cancelled waiter asks the scan to stop cooperatively and still waits until its
        threads have ended and its guards are released, then re-raises CancelledError.
        """
        task = self._task
        if task is None:
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if me is not None and me.cancelling():  # the WAITER was cancelled, not the scan
                if stop_on_cancel:
                    if not task.done() and self._ctx is not None:
                        self._ctx.token.cancel(STOP_TASK_CANCELLED)
                    await _settle(task, "scan shutdown")
                    await self._join_release_thread()
                raise
        except Exception:  # noqa: BLE001 - the scan stores its own outcome; waiting never fails
            pass
        await self._join_release_thread()

    async def _join_release_thread(self) -> None:
        t = self._release_thread
        if t is not None:
            await _settle(asyncio.to_thread(t.join), "scan guard release")

    # --------------------------------------------------------------------- scan

    async def _watch_lock(self, ctx: _ScanContext, stop: asyncio.Event) -> None:
        """Stop the scan if the advisory lock connection is lost (checked every lock_check_seconds)."""
        interval = self._s.scanner_lock_check_seconds
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:  # bounded: a check that does not answer in time counts as a lost lock
                held = await asyncio.to_thread(self._lock.check, self._s.scanner_lock_check_timeout_seconds)
            except Exception as exc:  # noqa: BLE001 - treated as lost: never scan without the lock
                logger.error("Scan lock check failed: %s", type(exc).__name__)
                held = False
            if not held:
                logger.error("Scan %s: advisory lock lost; stopping the scan and all REST fills", ctx.run_id)
                ctx.budget.block(STOP_LOCK_LOST)
                ctx.token.cancel(STOP_LOCK_LOST)
                return

    async def _run_guarded(self, ctx: _ScanContext, params: dict[str, Any], refresh_universe: bool) -> None:
        ctx.started = True  # first statement: from here on, the finally below owns the cleanup
        t0 = time.monotonic()
        http0 = self._http.count
        status, error, summary, results = "failed", None, None, None
        interrupted = False
        deadline: asyncio.TimerHandle | None = None
        watcher: asyncio.Task | None = None
        stop_watch = asyncio.Event()
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.call_later(self._s.scanner_scan_timeout_seconds, ctx.token.cancel, STOP_SCAN_TIMEOUT)
            watcher = asyncio.create_task(self._watch_lock(ctx, stop_watch), name=f"scan-{ctx.run_id}-lock-watch")
            summary, results = await self._scan(ctx, params, refresh_universe)
        except asyncio.CancelledError:
            interrupted = True
            ctx.token.cancel(STOP_TASK_CANCELLED)
        except OperationCancelled:
            pass  # stopped while fetching the universe: status from the stop reason below
        except ExchangeError as exc:
            error = f"exchange error: {exc.category.value}"
        except Exception as exc:  # noqa: BLE001 - recorded, never crashes the app
            logger.exception("Scan %s failed", ctx.run_id)
            error = f"unexpected error: {type(exc).__name__}"
        finally:
            if deadline is not None:
                deadline.cancel()
            reason = ctx.token.reason  # why the scan stopped early (None = it ran to the end)
            ctx.token.cancel(STOP_CLEANUP)  # after an error: whatever still runs stops at its next check
            stop_watch.set()
            if watcher is not None:
                interrupted |= await _settle(watcher, "scan lock watcher")
            # Wait until every thread of this scan has really finished BEFORE releasing anything.
            interrupted |= await _settle(
                asyncio.to_thread(ctx.executor.shutdown, wait=True, cancel_futures=True), "scan threads")
            if error is None:
                if interrupted or reason == STOP_TASK_CANCELLED:
                    status, error = "cancelled", "task cancelled"
                elif reason is None:
                    status = "completed"
                elif reason == STOP_USER:
                    status = "cancelled"
                elif reason == STOP_SCAN_TIMEOUT:
                    error = f"scan timeout after {self._s.scanner_scan_timeout_seconds:g}s"
                elif reason == STOP_LOCK_LOST:
                    error = "scan stopped: the PostgreSQL advisory lock was lost (another scan may have started)"
                else:
                    error = f"scan stopped: {reason}"
            finished = self._clock()
            if summary is not None:
                summary["duration_seconds"] = round(time.monotonic() - t0, 3)
                summary["http_requests"] = self._http.count - http0 if self._http.available else None
            interrupted |= await _settle(asyncio.to_thread(
                self.runs.update, ctx.run_id, status=status, finished_at=finished,
                summary=_jsonable(summary) if summary else None,
                results=_jsonable(results) if results is not None else None, error=error,
                progress=self._progress()), f"storing scan run {ctx.run_id}")
            interrupted |= await _settle(asyncio.to_thread(
                self.runs.prune, self.exchange, self._s.scanner_keep_runs), "scan run pruning")
            self.state.status, self.state.finished_at, self.state.last_error = "idle", finished, error
            self._ctx = None
            try:
                await _settle(asyncio.to_thread(self._lock.release), "scan lock release")
            finally:
                self._busy.release()
            logger.info("Scan %s %s in %.1fs", ctx.run_id, status, time.monotonic() - t0)
        if interrupted:
            raise asyncio.CancelledError

    def _progress(self) -> dict[str, Any]:
        st = self.state
        return {"total": st.total, "done": st.done, "candidates": st.candidates, "preliminary": st.preliminary,
                "excluded": st.excluded, "errors": st.errors}

    def _in_scope(self, token: CancelToken, fn: Callable[..., T], *args: Any, **kw: Any) -> T:
        """Run ``fn`` in a scan thread with ``token`` installed for cooperative cancellation."""
        with cancellation_scope(token):
            token.raise_if_cancelled()
            return fn(*args, **kw)

    async def _scan(self, ctx: _ScanContext, p: dict[str, Any], refresh_universe: bool):
        loop = asyncio.get_running_loop()
        try:
            universe: UniverseSnapshot = await loop.run_in_executor(
                ctx.executor, lambda: self._in_scope(ctx.token, self.universe.get, refresh=refresh_universe))
            universe_note = None
        except RefreshCooldownError as exc:
            universe = await loop.run_in_executor(ctx.executor, lambda: self._in_scope(ctx.token, self.universe.get))
            universe_note = f"forced universe refresh skipped (cooldown, {exc.retry_after:.0f}s left); cached list used"
        selected, pre_excluded = self._select(universe, p)
        self.state.total = len(selected)
        now = self._clock()
        budget = ctx.budget
        queue: asyncio.Queue[Instrument] = asyncio.Queue()
        for inst in selected:
            queue.put_nowait(inst)
        results: list[dict[str, Any]] = []
        lock = asyncio.Lock()
        timeout = self._s.scanner_instrument_timeout_seconds

        async def worker() -> None:
            while not ctx.token.is_cancelled():
                try:
                    inst = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                itoken = CancelToken(parent=ctx.token)
                fut = loop.run_in_executor(ctx.executor, self._in_scope, itoken, self._analyse_instrument,
                                           inst, p, now, budget)
                done, _ = await asyncio.wait({fut}, timeout=timeout)
                if not done:
                    itoken.cancel(STOP_INSTRUMENT_TIMEOUT)
                    res = self._error_result(inst, now, f"instrument timeout after {timeout:g}s")
                    # Keep this slot busy until the thread really ends: no replacement thread is started
                    # while it runs. It stops at its next cancellation check; an in-flight HTTP request
                    # ends within its network timeout. Its late result is discarded.
                    t_wait = time.monotonic()
                    while not fut.done():
                        await asyncio.wait({fut}, timeout=WAIT_LOG_SECONDS)
                        if not fut.done():
                            logger.warning("Instrument %s: thread still finishing %.0fs after its timeout",
                                           inst.symbol, time.monotonic() - t_wait)
                    if not fut.cancelled():
                        fut.exception()  # retrieved on purpose: the late outcome is dropped
                else:
                    try:
                        res = fut.result()
                    except OperationCancelled as exc:
                        res = self._excluded_result(inst, now, [f"analysis_interrupted({exc.reason})"])
                    except Exception as exc:  # noqa: BLE001 - one instrument never fails the scan
                        logger.error("Scanner failed on %s: %s", inst.symbol, type(exc).__name__,
                                     exc_info=(type(exc), exc, exc.__traceback__))
                        res = self._error_result(inst, now, f"analysis error: {type(exc).__name__}")
                async with lock:
                    results.append(res)
                    st = self.state
                    st.done += 1
                    st.candidates += res["status"] == "CANDIDATE"
                    st.preliminary += res["status"] == "PRELIMINARY"
                    st.excluded += res["status"] == "EXCLUDED"
                    st.errors += res["status"] == "ERROR"
                    if st.done % 10 == 0 or st.done == st.total:
                        await asyncio.to_thread(self.runs.update, ctx.run_id, progress=self._progress())

        n_workers = max(1, min(self._s.scanner_max_concurrency, len(selected)))
        await asyncio.gather(*(worker() for _ in range(n_workers)))
        stop = ctx.token.reason
        if stop:
            label = "scan_cancelled_before_analysis" if stop == STOP_USER else f"scan_stopped_before_analysis({stop})"
            seen = {r["instrument"] for r in results}
            results.extend(self._excluded_result(inst, now, [label]) for inst in selected if inst.symbol not in seen)
        results.extend(pre_excluded)
        summary = self._summarise(universe, selected, results, p, budget, stop)
        if universe_note:
            summary["universe_note"] = universe_note
        return summary, self._order(results)

    # ---------------------------------------------------------------- selection

    def _select(self, universe: UniverseSnapshot, p: dict[str, Any]) -> tuple[list[Instrument], list[dict[str, Any]]]:
        now = self._clock()
        include, exclude = set(p["include_symbols"]), set(p["exclude_symbols"])
        kept, excluded = [], []
        for inst in universe.eligible:
            reasons = []
            if include and inst.symbol not in include:
                reasons.append("not_in_include_list")
            if inst.symbol in exclude:
                reasons.append("in_exclude_list")
            if p["min_quote_volume_24h"] > 0:
                if inst.quote_volume_24h is None:
                    reasons.append("liquidity_unknown")
                elif inst.quote_volume_24h < p["min_quote_volume_24h"]:
                    reasons.append(f"below_min_quote_volume_24h({inst.quote_volume_24h:.0f} < {p['min_quote_volume_24h']:g})")
            if reasons:
                if inst.symbol in include or not include:  # do not flood results with every non-included symbol
                    excluded.append(self._excluded_result(inst, now, reasons))
            else:
                kept.append(inst)
        kept.sort(key=lambda i: (-(i.quote_volume_24h or -1.0), i.symbol))  # most liquid first, deterministic
        for inst in kept[p["max_symbols"]:]:
            excluded.append({**self._excluded_result(inst, now, [f"over_max_symbols({p['max_symbols']})"]),
                             "status": "NOT_SELECTED"})  # eligible but outside this scan's limit: not analysed
        return kept[: p["max_symbols"]], excluded

    # ----------------------------------------------------------- per instrument

    def _maybe_fill(self, inst: Instrument, tf: Timeframe, p: dict[str, Any], now: datetime, budget: _Budget,
                    warnings: list[str]) -> list[Any]:
        rows = self._candles.get_candles(self.exchange, inst.symbol, tf, limit=p["candles"])
        closed = [r for r in rows if r.close_time <= now]
        age_bars = (now - closed[-1].close_time).total_seconds() / tf.seconds if closed else None
        need = len(closed) < p["min_candles"] or age_bars is None or age_bars > p["max_staleness_bars"]
        if need and p["fill_missing"]:
            raise_if_cancelled()  # no new REST work for a cancelled instrument / scan
            if budget.take():
                try:
                    self._market.recover_recent(inst.symbol, tf, p["fill_candles"])
                    budget.success()
                    raise_if_cancelled()
                    rows = self._candles.get_candles(self.exchange, inst.symbol, tf, limit=p["candles"])
                    warnings.append(f"FILLED_FROM_REST({tf.value})")
                except ExchangeError as exc:
                    warnings.append(f"FILL_FAILED({tf.value}: {exc.category.value})")
                    budget.failure(exc.category)  # fatal error or N in a row -> no more fills this scan
            else:
                warnings.append(f"FILL_SKIPPED({tf.value}: {'blocked: ' + budget.blocked if budget.blocked else 'budget exhausted'})")
        return rows

    def _analyse_instrument(self, inst: Instrument, p: dict[str, Any], now: datetime, budget: _Budget) -> dict[str, Any]:
        # Cooperative cancellation checkpoints (no-op without a token, e.g. direct calls in tests).
        raise_if_cancelled()
        scan_warnings: list[str] = []
        per_tf: dict[str, dict[str, Any]] = {}
        vol_change: dict[str, float | None] = {}
        for name in p["timeframes"]:
            raise_if_cancelled()
            tf = Timeframe(name)
            rows = self._maybe_fill(inst, tf, p, now, budget, scan_warnings)
            raise_if_cancelled()
            series = build_series(rows, tf, now=now)
            per_tf[name] = analyze_series(series, now)
            vol_change[name] = _volatility_change(series)
        raise_if_cancelled()
        mtf = compare_timeframes(per_tf)
        primary_tf = p["primary_timeframe"]
        primary = per_tf[primary_tf]
        conditions = derive_conditions(primary, mtf, vol_change[primary_tf]) if "trend" in primary else []
        reasons = self._eligibility(primary, primary_tf, p, now, conditions)
        base = self._base_result(inst, now, per_tf, mtf, vol_change, scan_warnings, p)
        base["conditions"] = conditions
        if reasons:
            return {**base, "status": "EXCLUDED", "exclusion_reasons": reasons, "score": None, "ranking": None,
                    "explanations": [f"excluded: {r}" for r in reasons]}
        others = {tf: r for tf, r in per_tf.items() if tf != primary_tf}
        ranking = score_instrument(primary, mtf, conditions, p["weights"], others)
        explanations = [f"{c['condition']}: {c['evidence']}" for c in conditions] + [
            f"{k} = {v['value']:.2f} x weight {v['weight']:g} -> {v['points']:.1f} pts ({v['explanation']})"
            for k, v in ranking["components"].items()]
        if ranking["quality_penalties"]:
            explanations.append(f"quality factor {ranking['quality_factor']} from {ranking['quality_penalties']}")
        preliminary = self._preliminary_reasons(per_tf)
        if preliminary:
            explanations.insert(0, "PRELIMINARY (not in the main ranking): " + "; ".join(preliminary))
        return {**base, "status": "PRELIMINARY" if preliminary else "CANDIDATE", "exclusion_reasons": [],
                "preliminary_reasons": preliminary, "score": ranking["score"], "ranking": ranking,
                "explanations": explanations}

    @staticmethod
    def _preliminary_reasons(per_tf: dict[str, dict[str, Any]]) -> list[str]:
        """Why an otherwise eligible instrument is only PRELIMINARY: some analysed timeframe has too
        little history for every indicator to converge (EMA 200), unconverged indicators, or no
        usable data. Such instruments are ranked separately, never mixed into the main ranking."""
        full = ind.converged_candles("ema_200")
        reasons = []
        for tf, r in per_tf.items():
            status = r.get("status")
            codes = {w.get("code") for w in r.get("warnings", [])}
            n = r.get("candle_count", 0)
            if status == "NO_DATA":
                reasons.append(f"no_data({tf})")
            elif status == "INSUFFICIENT_DATA":
                reasons.append(f"insufficient_history({tf}: {n} candles)")
            elif status == "ERROR":
                reasons.append(f"analysis_error({tf})")
            else:
                if "PARTIAL_HISTORY" in codes:
                    reasons.append(f"partial_history({tf}: {n} < {full} candles)")
                if "INDICATOR_NOT_CONVERGED" in codes:
                    reasons.append(f"indicators_not_converged({tf})")
        return reasons

    def _eligibility(self, primary: dict[str, Any], tf_name: str, p: dict[str, Any], now: datetime,
                     conditions: list[dict[str, Any]]) -> list[str]:
        tf = Timeframe(tf_name)
        status = primary.get("status")
        if status == "NO_DATA":
            return [f"no_data({tf_name})"]
        if status == "ERROR":
            return [f"analysis_error({tf_name})"]
        reasons = []
        n = primary.get("candle_count", 0)
        if n < p["min_candles"]:
            reasons.append(f"insufficient_history({tf_name}: {n} < {p['min_candles']})")
        last_close = primary.get("last_close_time")
        if last_close is not None:
            age = (now - last_close).total_seconds() / tf.seconds
            if age > p["max_staleness_bars"]:
                reasons.append(f"stale_data({tf_name}: {age:.1f} bars > {p['max_staleness_bars']:g})")
        if status == "INSUFFICIENT_DATA" or (primary.get("trend") or {}).get("classification") in (None, "INSUFFICIENT_DATA"):
            reasons.append(f"insufficient_data_for_trend({tf_name})")
        if reasons:
            return reasons
        atr_pct = (primary.get("volatility") or {}).get("atr_percent_of_price")
        if p["min_atr_percent"] is not None or p["max_atr_percent"] is not None:
            if atr_pct is None:
                reasons.append("volatility_unknown")
            elif p["min_atr_percent"] is not None and atr_pct < p["min_atr_percent"]:
                reasons.append(f"volatility_below_min(ATR {atr_pct:.3f}% < {p['min_atr_percent']:g}%)")
            elif p["max_atr_percent"] is not None and atr_pct > p["max_atr_percent"]:
                reasons.append(f"volatility_above_max(ATR {atr_pct:.3f}% > {p['max_atr_percent']:g}%)")
        allowed = set(p["allowed_conditions"])
        if allowed and not allowed & {c["condition"] for c in conditions}:
            reasons.append(f"no_allowed_condition({sorted(allowed)})")
        return reasons

    # ------------------------------------------------------------------ results

    def _base_result(self, inst: Instrument, now: datetime, per_tf: dict[str, dict[str, Any]], mtf: dict[str, Any],
                     vol_change: dict[str, float | None], scan_warnings: list[str], p: dict[str, Any]) -> dict[str, Any]:
        compact = {}
        for tf, r in per_tf.items():
            trend, vol, volume, stc = r.get("trend") or {}, r.get("volatility") or {}, r.get("volume") or {}, r.get("structure") or {}
            compact[tf] = {
                "status": r.get("status"), "candle_count": r.get("candle_count"), "freshness": r.get("freshness"),
                "data_quality": r.get("data_quality"), "states": r.get("states"),
                "trend": {"classification": trend.get("classification"), "score": trend.get("score"),
                          "adx": (trend.get("strength") or {}).get("adx"), "category": (trend.get("strength") or {}).get("category")},
                "volatility": {"state": vol.get("state"), "atr_percent_of_price": vol.get("atr_percent_of_price"),
                               "atr_percentile": vol.get("atr_percentile"), "change_ratio_20": vol_change.get(tf)},
                "volume": {"state": volume.get("state"), "recent_5_to_previous_20_ratio": volume.get("recent_5_to_previous_20_ratio"),
                           "relative_volume_last_candle": volume.get("relative_volume_last_candle")},
                "structure": {"structure": stc.get("structure"), "consolidation": (stc.get("consolidation") or {}).get("detected"),
                              "events": [e["type"] for e in stc.get("events", [])],
                              "nearest_support": (stc.get("support_zones") or [None])[0],
                              "nearest_resistance": (stc.get("resistance_zones") or [None])[0]},
                "warnings": [w["code"] for w in r.get("warnings", [])],
            }
        return {
            "exchange": self.exchange, "instrument": inst.symbol, "scanned_at": now,
            "liquidity": {"quote_volume_24h_approx": inst.quote_volume_24h, "last_price": inst.last_price},
            "primary_timeframe": p["primary_timeframe"],
            "timeframes_analyzed": [tf for tf, r in per_tf.items() if r.get("status") in ("OK", "PARTIAL")],
            "data_freshness": {tf: (r.get("freshness") or {}).get("status", "NO_DATA") for tf, r in per_tf.items()},
            "timeframes": compact,
            "multi_timeframe": {k: mtf.get(k) for k in ("agreement", "trend_by_timeframe", "timeframes_excluded",
                                                        "excluded_reasons", "volatility_comparison")},
            "warnings": scan_warnings + [f"{tf}:{w}" for tf, r in compact.items() for w in r["warnings"]],
        }

    def _excluded_result(self, inst: Instrument, now: datetime, reasons: list[str]) -> dict[str, Any]:
        return {"exchange": self.exchange, "instrument": inst.symbol, "scanned_at": now, "status": "EXCLUDED",
                "liquidity": {"quote_volume_24h_approx": inst.quote_volume_24h, "last_price": inst.last_price},
                "exclusion_reasons": reasons, "score": None, "ranking": None, "conditions": [],
                "explanations": [f"excluded: {r}" for r in reasons], "warnings": []}

    def _error_result(self, inst: Instrument, now: datetime, error: str) -> dict[str, Any]:
        return {**self._excluded_result(inst, now, []), "status": "ERROR", "error": error,
                "explanations": [error]}

    @staticmethod
    def _order(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Main ranking (CANDIDATE, ``rank``) first, then the separate PRELIMINARY ranking
        (``preliminary_rank``), then everything unranked. The two rankings never share numbers."""
        order = {"CANDIDATE": 0, "PRELIMINARY": 1, "EXCLUDED": 2, "ERROR": 3, "NOT_SELECTED": 4}
        out = sorted(results, key=lambda r: (order[r["status"]], -(r["score"] or 0.0), r["instrument"]))
        n = m = 0
        for r in out:
            r["rank"] = r["preliminary_rank"] = None
            if r["status"] == "CANDIDATE":
                n += 1
                r["rank"] = n
            elif r["status"] == "PRELIMINARY":
                m += 1
                r["preliminary_rank"] = m
        return out

    def _summarise(self, universe: UniverseSnapshot, selected: list[Instrument], results: list[dict[str, Any]],
                   p: dict[str, Any], budget: _Budget, stop_reason: str | None) -> dict[str, Any]:
        cands = sorted([r for r in results if r["status"] == "CANDIDATE"], key=lambda r: (-r["score"], r["instrument"]))
        prelim = sorted([r for r in results if r["status"] == "PRELIMINARY"], key=lambda r: (-r["score"], r["instrument"]))
        counts: dict[str, int] = {}
        for r in cands + prelim:
            for c in r["conditions"]:
                counts[c["condition"]] = counts.get(c["condition"], 0) + 1
        fresh: dict[str, dict[str, int]] = {tf: {} for tf in p["timeframes"]}
        for r in results:
            for tf, f in (r.get("data_freshness") or {}).items():
                fresh[tf][f] = fresh[tf].get(f, 0) + 1
        reasons: dict[str, int] = {}
        for r in results:
            for reason in r.get("exclusion_reasons", []):
                key = reason.split("(")[0]
                reasons[key] = reasons.get(key, 0) + 1
        return {
            "exchange": self.exchange,
            "universe": universe.summary(),
            "instruments_discovered": universe.total_listed,
            "instruments_eligible": len(universe.eligible),
            "instruments_selected": len(selected),
            "instruments_analyzed": sum(1 for r in results if "timeframes" in r),
            "instruments_candidates": len(cands),
            "instruments_preliminary": len(prelim),
            "instruments_excluded": sum(1 for r in results if r["status"] == "EXCLUDED"),
            "instruments_not_selected": sum(1 for r in results if r["status"] == "NOT_SELECTED"),
            "instruments_with_errors": sum(1 for r in results if r["status"] == "ERROR"),
            "exclusion_reasons": reasons,
            "data_freshness": fresh,
            "conditions": counts,
            "rest_filled_series": budget.used,
            "rest_fill_blocked": budget.blocked,
            "rest_fill_failures": budget.failures,
            "cancelled": stop_reason == STOP_USER,
            "stop_reason": stop_reason,
            "top_candidates": [{"rank": i + 1, "instrument": r["instrument"], "score": r["score"],
                                "conditions": [c["condition"] for c in r["conditions"]]} for i, r in enumerate(cands[:10])],
            "top_preliminary": [{"preliminary_rank": i + 1, "instrument": r["instrument"], "score": r["score"],
                                 "preliminary_reasons": r["preliminary_reasons"]} for i, r in enumerate(prelim[:10])],
            "ranking_note": ("main ranking = instruments whose every analysed timeframe has converged indicators; "
                             "PRELIMINARY = eligible but with partial history / unconverged indicators, ranked "
                             "separately (see preliminary_reasons)"),
            "params": p,
            "disclaimer": SCANNER_DISCLAIMER,
        }


SCANNER_DISCLAIMER = (
    "Market discovery only. Scores rank how pronounced descriptive conditions are in stored data; they are "
    "not trading signals, not probabilities of profit and not prediction accuracy. " + DISCLAIMER
)


def _volatility_change(series: Any) -> float | None:
    """ATR(14) now / ATR(14) VOLATILITY_CHANGE_LOOKBACK candles ago, both converged (Stage 5 ATR function)."""
    if len(series) < 2:
        return None
    atr = ind.atr(series.high, series.low, series.close, 14)
    i_now, i_then = len(atr) - 1, len(atr) - 1 - VOLATILITY_CHANGE_LOOKBACK
    if i_then < ind.converged_candles("atr_14") - 1 or atr[i_then] in (None, 0) or atr[i_now] is None:
        return None
    return atr[i_now] / atr[i_then]


def create_scanner_service(settings: Settings, engine: Engine) -> ScannerService:
    from app.market_data.api import get_adapter_for  # shared adapter = shared rate limiter with /market

    return ScannerService(settings=settings, engine=engine, adapter=get_adapter_for(settings.scanner_exchange))
