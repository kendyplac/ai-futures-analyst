"""Regression tests for the four LOW findings of the final Stage 6 audit (synthetic data, stub exchanges).

F1 guards released when the scan task is cancelled before its first step; wait() never cancels the
scan. F2 universe refresh cooldown counted from every attempt. F3 bounded advisory-lock check.
F4 weight normalisation (no overflow).
"""

import asyncio
import math
import random
import threading
import time

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from app.config.settings import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.stream.lock import SingleInstanceLock, _local_locks
from app.scanner.ranking import COMPONENTS, normalised_weights, score_instrument
from app.scanner.service import STOP_LOCK_LOST, ScannerService, scan_params
from app.scanner.universe import RefreshCooldownError, UniverseService
from tests.scanner_helpers import H1, NOW, ScanAdapter, c, make_settings, seed, trend_closes
from tests.test_scanner_hardening import SlowFill, primary, probe, scan_threads

# ------------------------------------------------------------------ F1: early cancellation


def test_cancel_right_after_start_releases_the_guards_and_allows_a_new_scan(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=3)
        svc.delay = 0.0
        run_id = await svc.start(scan_params(s), manual=False)
        svc._task.cancel()  # before the task's first step: its body (and finally) never runs
        await svc.wait()
        assert not svc._busy.locked() and not svc._lock.held and svc.state.status == "idle"
        assert svc.events == [] and scan_threads() == []  # nothing was ever analysed
        run = svc.runs.get(run_id)
        assert run.status == "failed" and run.error == "cancelled before the scan started"
        out = await svc.run_to_completion(scan_params(s))  # a new scan can start
        assert out["status"] == "completed"
        other, _ = probe(stream_engine, n=1)  # and another "process" too
        other.delay = 0.0
        assert (await other.run_to_completion(scan_params(s)))["status"] == "completed"

    asyncio.run(main())


def test_cancelling_a_started_scan_does_not_trigger_the_early_release_path(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=2, scanner_max_concurrency=2)
        svc.delay = 0.3
        await svc.start(scan_params(s), manual=False)
        while svc.active < 2:
            await asyncio.sleep(0.01)
        svc._task.cancel()
        await svc.wait()
        assert svc._release_thread is None  # the normal cleanup ran, exactly once
        assert svc.active == 0 and scan_threads() == [] and not svc._busy.locked()

    asyncio.run(main())


def test_cancelling_wait_does_not_cancel_the_scan(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=4, scanner_max_concurrency=2)
        svc.delay = 0.2
        run_id = await svc.start(scan_params(s), manual=False)
        waiter = asyncio.create_task(svc.wait())
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert svc.state.status == "running" and not svc._task.done()  # the scan goes on
        await svc.wait()
        run = svc.runs.get(run_id)
        assert run.status == "completed" and len(run.results) == 4
        assert scan_threads() == [] and not svc._busy.locked()

    asyncio.run(main())


def test_wait_with_stop_on_cancel_stops_the_scan_and_waits_for_its_threads(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=10, scanner_max_concurrency=2)
        svc.delay, svc.cooperative = 30.0, True
        run_id = await svc.start(scan_params(s), manual=False)
        waiter = asyncio.create_task(svc.wait(stop_on_cancel=True))  # as the app's periodic loop does
        while svc.active < 2:
            await asyncio.sleep(0.01)
        t0 = time.monotonic()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        # When the waiter returns, every thread has ended and the guards are free.
        assert time.monotonic() - t0 < 5 and svc.active == 0 and scan_threads() == []
        assert not svc._busy.locked() and not svc._lock.held
        run = svc.runs.get(run_id)
        assert run.status == "cancelled" and run.error == "task cancelled"

    asyncio.run(main())


# ------------------------------------------------------------------ F2: refresh cooldown


class FailingList(ScanAdapter):
    def __init__(self, *a, delay=0.0, **kw):
        super().__init__(*a, **kw)
        self.fail = True
        self.delay = delay
        self._calls_lock = threading.Lock()

    def list_contracts(self):
        with self._calls_lock:
            self.list_calls += 1
        time.sleep(self.delay)
        if self.fail:
            raise ExchangeError(FailureCategory.TIMEOUT)
        return self._contracts if hasattr(self, "_contracts") else super().list_contracts()


def _universe(ad, t):
    return UniverseService(ad, 3600, monotonic=lambda: t[0], refresh_cooldown_seconds=300)


def test_cooldown_applies_after_failed_attempts():
    t = [0.0]
    ad = FailingList([c("A1-USDT-SWAP")])
    u = _universe(ad, t)
    with pytest.raises(ExchangeError):
        u.get(refresh=True)  # first attempt fails
    for now in (1.0, 50.0, 299.0):
        t[0] = now
        with pytest.raises(RefreshCooldownError) as exc:
            u.get(refresh=True)
        assert "last attempt failed (timeout)" in str(exc.value)
        with pytest.raises(RefreshCooldownError):
            u.get(throttle=True)  # API path without refresh: no cache -> also throttled
    assert ad.list_calls == 1  # no exchange request during the cooldown
    t[0] = 301.0
    with pytest.raises(ExchangeError):
        u.get(refresh=True)  # cooldown over: a new attempt is made
    assert ad.list_calls == 2


def test_failed_refresh_keeps_the_previous_snapshot_and_successful_refresh_restarts_the_cooldown():
    t = [0.0]
    ad = FailingList([c("A1-USDT-SWAP")])
    ad.fail = False
    u = _universe(ad, t)
    good = u.get(refresh=True)
    t[0] = 10.0
    with pytest.raises(RefreshCooldownError):  # successful attempts start the cooldown too
        u.get(refresh=True)
    t[0] = 400.0
    ad.fail = True
    with pytest.raises(ExchangeError):
        u.get(refresh=True)
    assert u.get() is good  # the valid snapshot survived the failure
    t[0] = 4000.0  # TTL expired, last attempt failed long ago: API callers may try once more
    with pytest.raises(ExchangeError):
        u.get(throttle=True)
    t[0] = 4010.0  # ... and inside the cooldown they get the expired snapshot, without a request
    calls = ad.list_calls
    assert u.get(throttle=True) is good and ad.list_calls == calls
    t[0] = 4400.0
    ad.fail = False
    fresh = u.get(refresh=True)
    assert fresh is not good and u.get() is fresh


def test_parallel_refreshes_make_a_single_exchange_request():
    ad = FailingList([c("A1-USDT-SWAP")], delay=0.2)
    u = UniverseService(ad, 3600, refresh_cooldown_seconds=300)
    outcomes: list[str] = []
    lock = threading.Lock()

    def call():
        try:
            u.get(refresh=True)
            r = "ok"
        except RefreshCooldownError:
            r = "cooldown"
        except ExchangeError:
            r = "exchange_error"
        with lock:
            outcomes.append(r)

    threads = [threading.Thread(target=call) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert ad.list_calls == 1
    assert sorted(outcomes) == ["cooldown"] * 7 + ["exchange_error"]


# ------------------------------------------------------------------ F3: bounded lock check


class FakeConn:
    def __init__(self, hang=None, error=None):
        self.hang, self.error = hang, error
        self.statements: list[str] = []
        self.closed = threading.Event()
        self.invalidated = False

    def execute(self, stmt, *a, **k):
        self.statements.append(str(stmt))
        if self.hang is not None:
            self.hang.wait()
        if self.error:
            raise self.error

    def invalidate(self):
        self.invalidated = True

    def close(self):
        self.closed.set()


def _held_lock(conn, name="afa-test-lock"):
    lock = SingleInstanceLock(engine=None, name=name)  # engine unused once a connection is set
    lock._conn, lock._held = conn, True
    return lock


def test_hanging_lock_check_times_out_and_abandons_the_connection():
    release = threading.Event()
    conn = FakeConn(hang=release)
    lock = _held_lock(conn)
    t0 = time.monotonic()
    assert lock.check(0.2) is False
    assert time.monotonic() - t0 < 1.0
    assert lock._conn is None and not lock.held
    t1 = time.monotonic()
    lock.release()  # no-op: never blocks on the abandoned connection
    assert time.monotonic() - t1 < 0.1 and conn.statements == ["SELECT 1"]
    assert not conn.closed.is_set()  # not closed while the probe still uses it
    release.set()
    assert conn.closed.wait(2)  # closed in the background once the probe returned
    assert conn.invalidated  # session ended, never handed back to the connection pool


def test_lock_check_success_and_error():
    ok = _held_lock(FakeConn())
    assert ok.check(1.0) is True and ok.held
    bad = _held_lock(FakeConn(error=RuntimeError("connection reset")))
    assert bad.check(1.0) is False and not bad.held


class HangingProbeLock(SingleInstanceLock):
    """SQLite in-process lock whose check probes a connection that never answers (test only)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.unblock = threading.Event()

    def try_acquire(self):
        got = super().try_acquire()
        if got:
            self._conn = FakeConn(hang=self.unblock)
        return got

    def release(self):
        _local_locks.discard(self._name)
        super().release()


def test_hanging_lock_check_does_not_delay_the_scan_end(stream_engine):
    syms = [f"H{i}-USDT-SWAP" for i in range(10)]
    s = make_settings(scanner_timeframes=["1h"], scanner_max_concurrency=1, scanner_lock_check_seconds=0.1,
                      scanner_lock_check_timeout_seconds=0.3)
    svc = SlowFill(settings=s, engine=stream_engine, adapter=ScanAdapter([c(x) for x in syms]), clock=lambda: NOW)
    svc.delay = 0.3
    svc._lock = HangingProbeLock(stream_engine, "afa-scanner-okx-hang")
    t0 = time.monotonic()
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    took = time.monotonic() - t0
    try:
        assert took < 2.0  # bounded by interval + timeout + one thread drain, not by the hung check
        assert out["status"] == "failed" and out["summary"]["stop_reason"] == STOP_LOCK_LOST
        assert scan_threads() == [] and not svc._busy.locked()
    finally:
        svc._lock.unblock.set()


def test_lock_checks_pass_during_a_normal_scan(stream_engine):
    seed(stream_engine, "UPP-USDT-SWAP", trend_closes(700, 1.0), H1)
    s = make_settings(scanner_timeframes=["1h"], scanner_lock_check_seconds=0.1, scanner_lock_check_timeout_seconds=1)
    svc = SlowFill(settings=s, engine=stream_engine, adapter=ScanAdapter([c("UPP-USDT-SWAP")]), clock=lambda: NOW)
    svc.delay = 0.5
    checks = []
    real_check = svc._lock.check
    svc._lock.check = lambda timeout: (checks.append(timeout), real_check(timeout))[1]
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    assert out["status"] == "completed" and len(checks) >= 2 and set(checks) == {1}


def test_postgres_abandoned_session_still_blocks_other_lock_holders(stream_engine):
    if stream_engine.dialect.name != "postgresql":
        pytest.skip("advisory locks exist only on PostgreSQL")
    name = "afa-test-abandon"
    first = SingleInstanceLock(stream_engine, name)
    assert first.try_acquire()
    real = first._conn
    unblock = threading.Event()

    class Hanging:  # the real session stays alive; only the probe hangs
        def execute(self, stmt, *a, **k):
            unblock.wait()
            return real.execute(stmt, *a, **k)

        def invalidate(self):
            real.invalidate()

        def close(self):
            real.close()

    first._conn = Hanging()
    assert first.check(0.2) is False and not first.held
    second = SingleInstanceLock(stream_engine, name)
    assert second.try_acquire() is False  # the old session still holds it: no unsafe double lock
    unblock.set()  # probe returns, the abandoned connection is invalidated, its session ends
    deadline = time.monotonic() + 5
    while not second.try_acquire():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    second.release()
    with stream_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = :k"),
                            {"k": second._key}).scalar() == 0


# ------------------------------------------------------------------ F4: weights


def score(weights, **kw):
    return score_instrument(primary(**kw), {"agreement": "ALIGNED_BULLISH"}, [], weights, {})


@pytest.mark.parametrize("big", [1e300, 1e306, 1e308, 1.7976931348623157e308])
def test_huge_equal_weights_score_like_unit_weights(big):
    r = score({k: big for k in COMPONENTS})
    ref = score({k: 1.0 for k in COMPONENTS})
    assert r["score"] == ref["score"] and 0 <= r["score"] <= 100
    assert r["components"]["trend_strength"]["weight"] == big  # configured value is shown unchanged
    Settings(_env_file=None, scanner_weights={k: big for k in COMPONENTS})  # accepted by the settings


def test_mixed_large_and_small_weights_keep_their_proportions():
    w = {k: 1.0 for k in COMPONENTS}
    w["trend_strength"] = 1e308
    shares = normalised_weights(w)
    assert shares["trend_strength"] == pytest.approx(1.0) and abs(sum(shares.values()) - 1) < 1e-12
    r = score(w)
    comp = r["components"]["trend_strength"]["value"]
    assert r["score"] == pytest.approx(100 * comp * r["quality_factor"], abs=0.01)
    mixed = {"trend_strength": 1e308, "trend_consistency": 1e-308, "timeframe_agreement": 0.0,
             "relative_volume": 5e-324, "volatility": 3e307, "structure": 1.0}
    rm = score(mixed)
    assert math.isfinite(rm["score"]) and 0 <= rm["score"] <= 100


def test_weight_fuzz_over_the_whole_float_range():
    rng = random.Random(11)
    for _ in range(2000):
        w = {k: rng.choice([0.0, 10 ** rng.uniform(-320, 308)]) for k in COMPONENTS}
        if max(w.values()) == 0:
            w["structure"] = 1.0
        r = score(w, adx=rng.uniform(0, 100), pct=rng.uniform(0, 100), ratio=rng.uniform(0, 5))
        assert math.isfinite(r["score"]) and 0 <= r["score"] <= 100


@pytest.mark.parametrize("bad, msg", [
    ({k: 0.0 for k in COMPONENTS}, "not all zero"),
    ({"structure": -1.0}, ">= 0"),
    ({"structure": float("nan")}, "finite"),
    ({"structure": float("inf")}, "finite"),
])
def test_invalid_weights_are_rejected_at_configuration_time(bad, msg):
    with pytest.raises(ValidationError, match=msg):
        Settings(_env_file=None, scanner_weights=bad)


def test_normal_weights_are_unchanged():
    s = Settings(_env_file=None)
    shares = normalised_weights(s.scanner_weights)
    assert shares == pytest.approx(s.scanner_weights)  # defaults already sum to 1


def test_scan_with_huge_configured_weights_ranks_instead_of_erroring(stream_engine):
    seed(stream_engine, "UPP-USDT-SWAP", trend_closes(700, 1.0), H1)
    s = make_settings(scanner_timeframes=["1h"], scanner_weights={k: 1e308 for k in COMPONENTS})
    svc = ScannerService(settings=s, engine=stream_engine, adapter=ScanAdapter([c("UPP-USDT-SWAP")]), clock=lambda: NOW)
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    [r] = svc.runs.latest(svc.exchange).results
    assert out["status"] == "completed" and r["status"] == "CANDIDATE" and 0 < r["score"] <= 100
