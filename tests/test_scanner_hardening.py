"""Regression tests for the Stage 6 audit findings (synthetic data and stub exchanges only).

H1 thread bound and cooperative cancellation, H2 lock held until every thread ended, H3 start
failures release the guards, M1 lost advisory lock, M5 fill circuit breaker, M6 PRELIMINARY
ranking, L1-L4 ranking guards, and the cancellation hooks of the shared HTTP layer.
"""

import asyncio
import math
import random
import threading
import time

import httpx
import pytest
from sqlalchemy import text

from app.market_data.cancellation import CancelToken, OperationCancelled, cancellation_scope, current_token
from app.market_data.errors import ExchangeError, FailureCategory
from app.scanner.ranking import COMPONENTS, score_instrument, validate_weights
from app.scanner.service import STOP_LOCK_LOST, ScanBusyError, ScannerService, _Budget, scan_params
from app.scanner.universe import RefreshCooldownError, UniverseService
from tests.scanner_helpers import H1, H4, NOW, ScanAdapter, c, make_settings, seed, trend_closes

DEFAULT_W = {k: 1.0 for k in COMPONENTS}


def scan_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("afa-scan-")]


class Probe(ScannerService):
    """Records when analysis threads run; ``cooperative`` decides whether they honour cancellation."""

    delay = 0.3
    cooperative = False

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.events: list[tuple[str, str, float]] = []  # (thread name, start|end, time)
        self.active = self.peak = 0
        self._probe_lock = threading.Lock()

    def _analyse_instrument(self, inst, p, now, budget):
        name = threading.current_thread().name
        with self._probe_lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.events.append((name, "start", time.monotonic()))
        try:
            if self.cooperative:
                current_token().sleep(self.delay)  # raises OperationCancelled when cancelled
            else:
                time.sleep(self.delay)  # ignores cancellation (worst case: blocking call)
            return self._excluded_result(inst, now, ["probe"])
        finally:
            with self._probe_lock:
                self.active -= 1
                self.events.append((name, "end", time.monotonic()))


def probe(engine, n=4, **kw):
    ad = ScanAdapter([c(f"P{i}-USDT-SWAP") for i in range(n)])
    s = make_settings(scanner_timeframes=["1h"], **kw)
    return Probe(settings=s, engine=engine, adapter=ad, clock=lambda: NOW), s


# ------------------------------------------------------------------ H1: threads

def test_timed_out_threads_never_exceed_the_concurrency_limit(stream_engine):
    """Before the fix: peak 8 threads at max_concurrency=2 and zombies after the scan."""
    svc, s = probe(stream_engine, n=8, scanner_max_concurrency=2, scanner_instrument_timeout_seconds=0.05)
    svc.delay = 0.25  # every instrument times out; the thread ignores cancellation
    peak_threads = [0]
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            peak_threads[0] = max(peak_threads[0], len(scan_threads()))
            time.sleep(0.005)

    w = threading.Thread(target=watch)
    w.start()
    try:
        out = asyncio.run(svc.run_to_completion(scan_params(s)))
    finally:
        stop.set()
        w.join()
    assert out["status"] == "completed" and out["summary"]["instruments_with_errors"] == 8
    assert svc.peak <= 2 and peak_threads[0] <= 2  # hard bound: active analyses AND OS threads
    assert svc.active == 0 and scan_threads() == []  # nothing keeps running after the scan
    run = svc.runs.latest(svc.exchange)
    assert len(run.results) == 8 and all(r["error"].startswith("instrument timeout") for r in run.results)


def test_hung_cooperative_thread_stops_soon_after_its_timeout(stream_engine):
    svc, s = probe(stream_engine, n=3, scanner_max_concurrency=1, scanner_instrument_timeout_seconds=0.05)
    svc.delay, svc.cooperative = 30.0, True  # would hang for 30 s per instrument without cancellation
    t0 = time.monotonic()
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    assert time.monotonic() - t0 < 5
    assert out["status"] == "completed" and out["summary"]["instruments_with_errors"] == 3
    assert scan_threads() == [] and svc.active == 0


def test_late_result_of_a_timed_out_thread_is_discarded(stream_engine):
    svc, s = probe(stream_engine, n=1, scanner_instrument_timeout_seconds=0.05)
    svc.delay = 0.2  # finishes (with a result) after its timeout
    asyncio.run(svc.run_to_completion(scan_params(s)))
    [r] = svc.runs.latest(svc.exchange).results
    assert r["status"] == "ERROR" and r["exclusion_reasons"] == []  # not the late "probe" result


# ------------------------------------------------------------------ H2: scan lock

def test_lock_is_held_until_threads_of_a_timed_out_scan_end(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=4, scanner_max_concurrency=2, scanner_scan_timeout_seconds=0.1)
        svc.delay = 0.5  # threads outlive the scan timeout
        other, _ = probe(stream_engine)
        run1 = await svc.start(scan_params(s), manual=False)
        await asyncio.sleep(0.25)  # scan timed out, its threads still run
        assert svc.active > 0
        with pytest.raises(ScanBusyError):
            await svc.start(scan_params(s), manual=False)
        with pytest.raises(ScanBusyError, match="another process"):
            await other.start(scan_params(s), manual=False)
        await svc.wait()
        assert svc.active == 0 and scan_threads() == []
        r1 = svc.runs.get(run1)
        assert r1.status == "failed" and r1.error.startswith("scan timeout")
        assert r1.summary["stop_reason"] == "scan_timeout"
        ended1 = max(t for _, e, t in svc.events if e == "end")
        svc.events.clear()
        svc._s = make_settings(scanner_timeframes=["1h"], scanner_max_concurrency=2)
        await svc.start(scan_params(svc._s), manual=False)  # free again immediately
        await svc.wait()
        started2 = min(t for _, e, t in svc.events if e == "start")
        assert started2 > ended1  # the new scan never overlaps the old one

    asyncio.run(main())


def test_cancel_stops_threads_and_releases_everything(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=10, scanner_max_concurrency=2)
        svc.delay, svc.cooperative = 30.0, True
        run_id = await svc.start(scan_params(s), manual=False)
        while svc.active < 2:
            await asyncio.sleep(0.01)
        t0 = time.monotonic()
        assert svc.request_cancel()
        await svc.wait()
        assert time.monotonic() - t0 < 5 and scan_threads() == [] and svc.active == 0
        run = svc.runs.get(run_id)
        assert run.status == "cancelled" and run.summary["stop_reason"] == "cancelled_by_user"
        reasons = [r["exclusion_reasons"][0] for r in run.results]
        assert reasons.count("analysis_interrupted(cancelled_by_user)") == 2
        assert reasons.count("scan_cancelled_before_analysis") == 8
        assert not svc._busy.locked() and not svc._lock.held

    asyncio.run(main())


def test_task_cancellation_waits_for_threads_before_releasing(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=2, scanner_max_concurrency=2)
        svc.delay = 0.3
        run_id = await svc.start(scan_params(s), manual=False)
        while svc.active < 2:
            await asyncio.sleep(0.01)
        svc._task.cancel()  # e.g. application shutdown
        await svc.wait()
        assert svc.active == 0 and scan_threads() == []
        assert svc.runs.get(run_id).status == "cancelled" and not svc._lock.held

    asyncio.run(main())


# ------------------------------------------------------------------ H3: start failures

def _boom(*_a, **_k):
    raise RuntimeError("injected failure")


def _cancelled(*_a, **_k):
    raise asyncio.CancelledError


@pytest.mark.parametrize("step", ["lock", "mark_interrupted", "create", "create_cancelled", "create_task"])
def test_failure_at_every_start_step_releases_the_guards(stream_engine, step):
    async def main():
        svc, s = probe(stream_engine, n=1)
        svc.delay = 0.0
        if step == "lock":
            svc._lock.try_acquire = _boom
        elif step == "mark_interrupted":
            svc.runs.mark_interrupted = _boom
        elif step == "create":
            svc.runs.create = _boom
        elif step == "create_cancelled":
            svc.runs.create = _cancelled
        else:
            svc._create_task = _boom
        expected = asyncio.CancelledError if step == "create_cancelled" else RuntimeError
        with pytest.raises(expected):  # never swallowed
            await svc.start(scan_params(s), manual=False)
        assert not svc._busy.locked() and not svc._lock.held and svc.state.status == "idle"
        latest = svc.runs.latest(svc.exchange)
        if step == "create_task":
            assert latest.status == "failed" and latest.error == "start failed: RuntimeError"
        other, _ = probe(stream_engine, n=1)  # another "process" can take the lock
        other.delay = 0.0
        assert (await other.run_to_completion(scan_params(s)))["status"] == "completed"
        for name in ("try_acquire", "mark_interrupted", "create", "_create_task"):
            for obj in (svc, svc.runs, svc._lock):
                obj.__dict__.pop(name, None)  # restore the real methods
        assert (await svc.run_to_completion(scan_params(s)))["status"] == "completed"

    asyncio.run(main())


def test_failing_run_storage_still_releases_the_guards(stream_engine):
    async def main():
        svc, s = probe(stream_engine, n=2)
        svc.delay = 0.0
        svc.runs.update = _boom  # progress and final store both fail (e.g. database down)
        await svc.start(scan_params(s), manual=False)
        await svc.wait()
        assert not svc._busy.locked() and not svc._lock.held and svc.state.status == "idle"
        assert svc.state.last_error == "unexpected error: RuntimeError" and scan_threads() == []
        del svc.runs.update
        out = await svc.run_to_completion(scan_params(s))
        assert out["status"] == "completed"

    asyncio.run(main())


def test_interrupted_running_rows_are_reconciled(stream_engine):
    svc, s = probe(stream_engine, n=1)
    svc.delay = 0.0
    crashed = svc.runs.create("okx", {}, NOW)  # left behind by a process that died mid-scan
    asyncio.run(svc.run_to_completion(scan_params(s)))
    run = svc.runs.get(crashed)
    assert run.status == "failed" and run.error.startswith("interrupted")


# ------------------------------------------------------------------ M1: lost lock

class LosingLock:
    """Wraps the real lock; reports it lost from the first check on."""

    def __init__(self, real):
        self.real, self.checks = real, 0

    @property
    def held(self):
        return self.real.held

    def try_acquire(self):
        return self.real.try_acquire()

    def check(self, timeout):
        self.checks += 1
        return False

    def release(self):
        self.real.release()


class CountingFill(ScanAdapter):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fetches = 0
        self.fail_left = 0
        self.category = FailureCategory.TIMEOUT

    def fetch_candles(self, symbol, timeframe, **kw):
        self.fetches += 1
        if self.fail_left:
            self.fail_left -= 1
            raise ExchangeError(self.category)
        return super().fetch_candles(symbol, timeframe, **kw)


class SlowFill(ScannerService):
    delay = 0.05

    def _analyse_instrument(self, inst, p, now, budget):
        current_token().sleep(self.delay)
        return super()._analyse_instrument(inst, p, now, budget)


def test_lost_lock_stops_the_scan_and_all_rest_fills(stream_engine):
    syms = [f"N{i:02d}-USDT-SWAP" for i in range(30)]
    ad = CountingFill([c(x) for x in syms])
    s = make_settings(scanner_timeframes=["1h"], scanner_fill_missing=True, scanner_max_concurrency=1,
                      scanner_lock_check_seconds=0.15, scanner_max_fill_series=100)
    svc = SlowFill(settings=s, engine=stream_engine, adapter=ad, clock=lambda: NOW)
    svc._lock = LosingLock(svc._lock)
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    assert out["status"] == "failed" and "advisory lock was lost" in out["error"]
    sm = out["summary"]
    assert sm["stop_reason"] == STOP_LOCK_LOST and sm["rest_fill_blocked"] == STOP_LOCK_LOST
    assert ad.fetches < len(syms) and sm["rest_filled_series"] == ad.fetches  # no fills after the loss
    run = svc.runs.latest(svc.exchange)
    assert any(r["exclusion_reasons"] == ["scan_stopped_before_analysis(advisory_lock_lost)"] for r in run.results)
    assert scan_threads() == [] and not svc._busy.locked() and not svc._lock.real.held


def test_real_postgres_lock_loss_is_detected(stream_engine):
    if stream_engine.dialect.name != "postgresql":
        pytest.skip("advisory locks exist only on PostgreSQL")

    async def main():
        syms = [f"Q{i:02d}-USDT-SWAP" for i in range(40)]
        s = make_settings(scanner_timeframes=["1h"], scanner_max_concurrency=1, scanner_lock_check_seconds=0.1)
        svc = SlowFill(settings=s, engine=stream_engine, adapter=ScanAdapter([c(x) for x in syms]), clock=lambda: NOW)
        run_id = await svc.start(scan_params(s), manual=False)
        await asyncio.sleep(0.05)
        with stream_engine.connect() as conn:  # kill the session that holds the advisory lock
            pid = conn.execute(text("SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND objid = :k AND granted"),
                               {"k": svc._lock._key}).scalar()
            assert pid is not None
            assert conn.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid}).scalar() is True
        await svc.wait()
        run = svc.runs.get(run_id)
        assert run.status == "failed" and run.summary["stop_reason"] == STOP_LOCK_LOST
        assert run.summary["instruments_analyzed"] < len(syms)
        other = SlowFill(settings=s, engine=stream_engine, adapter=ScanAdapter([c(syms[0])]), clock=lambda: NOW)
        assert (await other.run_to_completion(scan_params(s)))["status"] == "completed"

    asyncio.run(main())


# ------------------------------------------------------------------ M5: circuit breaker

def test_budget_circuit_breaker_unit():
    b = _Budget(10, max_consecutive_failures=2)
    assert b.take(); b.failure(FailureCategory.TIMEOUT)
    assert b.take(); b.success()  # recovery resets the streak
    assert b.take(); b.failure(FailureCategory.SERVER_ERROR)
    assert b.take() and b.blocked is None
    b.failure(FailureCategory.SERVER_ERROR)
    assert b.blocked.startswith("circuit_open(2 consecutive") and not b.take()
    f = _Budget(10, 5)
    f.failure(FailureCategory.REGIONAL_RESTRICTION)
    assert f.blocked == "regional_restriction"


def _fill_scan(engine, ad, **kw):
    s = make_settings(scanner_timeframes=["1h"], scanner_fill_missing=True, scanner_max_concurrency=1,
                      scanner_fill_max_consecutive_failures=2, scanner_max_fill_series=50, **kw)
    svc = ScannerService(settings=s, engine=engine, adapter=ad, clock=lambda: NOW)
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    return out, {r["instrument"]: r for r in svc.runs.latest(svc.exchange).results}


def test_circuit_breaker_stops_fills_but_not_analysis(stream_engine):
    seed(stream_engine, "AAA-USDT-SWAP", trend_closes(700, 1.0), H1)  # stored data: no fill needed
    syms = [f"E{i}-USDT-SWAP" for i in range(6)]
    ad = CountingFill([c("AAA-USDT-SWAP")] + [c(x) for x in syms])
    ad.fail_left = 10**6
    out, res = _fill_scan(stream_engine, ad)
    sm = out["summary"]
    assert out["status"] == "completed" and ad.fetches == 2 and sm["rest_fill_failures"] == 2
    assert sm["rest_fill_blocked"].startswith("circuit_open(2 consecutive fill failures, last: timeout)")
    skipped = [x for x in syms if any(w.startswith("FILL_SKIPPED(1h: blocked: circuit_open") for w in res[x]["warnings"])]
    assert len(skipped) == 4
    assert res["AAA-USDT-SWAP"]["status"] == "CANDIDATE"  # stored data still analysed


def test_fills_recover_after_a_temporary_error(stream_engine):
    syms = [f"T{i}-USDT-SWAP" for i in range(4)]
    ad = CountingFill([c(x) for x in syms])
    ad.fail_left = 1  # one timeout, then the exchange is fine again
    out, res = _fill_scan(stream_engine, ad)
    sm = out["summary"]
    assert sm["rest_fill_blocked"] is None and sm["rest_fill_failures"] == 1
    assert sum("FILLED_FROM_REST(1h)" in res[x]["warnings"] for x in syms) == 3
    ad.fail_left = 10**6
    out, _ = _fill_scan(stream_engine, CountingFill([c("Z1-USDT-SWAP"), c("Z2-USDT-SWAP"), c("Z3-USDT-SWAP")]))
    assert out["summary"]["rest_fill_blocked"] is None  # every scan starts with a closed breaker


# ------------------------------------------------------------------ M6: preliminary ranking

def test_partial_history_goes_to_the_separate_preliminary_ranking(stream_engine):
    full, short = "FUL-USDT-SWAP", "SRT-USDT-SWAP"
    seed(stream_engine, full, trend_closes(700, 0.3), H1)
    seed(stream_engine, full, trend_closes(700, 0.3), H4)
    seed(stream_engine, short, trend_closes(300, 3.0), H1)  # strong trend, but EMA 200 not converged
    seed(stream_engine, short, trend_closes(300, 3.0), H4)
    s = make_settings()
    svc = ScannerService(settings=s, engine=stream_engine, adapter=ScanAdapter([c(full), c(short)]), clock=lambda: NOW)
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    res = {r["instrument"]: r for r in svc.runs.latest(svc.exchange).results}
    assert res[full]["status"] == "CANDIDATE" and res[full]["rank"] == 1 and res[full]["preliminary_rank"] is None
    p = res[short]
    assert p["status"] == "PRELIMINARY" and p["rank"] is None and p["preliminary_rank"] == 1
    assert "partial_history(1h: 300 < 661 candles)" in p["preliminary_reasons"]
    assert "partial_history(4h: 300 < 661 candles)" in p["preliminary_reasons"]
    assert p["explanations"][0].startswith("PRELIMINARY (not in the main ranking)")
    sm = out["summary"]
    assert [x["instrument"] for x in sm["top_candidates"]] == [full]
    assert [x["instrument"] for x in sm["top_preliminary"]] == [short]
    assert sm["instruments_candidates"] == 1 and sm["instruments_preliminary"] == 1


def test_missing_other_timeframe_makes_an_instrument_preliminary(stream_engine):
    sym = "ONE-USDT-SWAP"
    seed(stream_engine, sym, trend_closes(700, 1.0), H1)  # no 4h data at all
    s = make_settings()
    svc = ScannerService(settings=s, engine=stream_engine, adapter=ScanAdapter([c(sym)]), clock=lambda: NOW)
    asyncio.run(svc.run_to_completion(scan_params(s)))
    [r] = svc.runs.latest(svc.exchange).results
    assert r["status"] == "PRELIMINARY" and r["preliminary_reasons"] == ["no_data(4h)"]


# ------------------------------------------------------------------ L1-L4: ranking guards

def primary(adx=35.0, score=3, pct=90.0, ratio=2.0, zone=0.5, atr=1.0, warnings=()):
    return {"trend": {"classification": "BULLISH_TREND", "score": score, "strength": {"adx": adx}},
            "volatility": {"atr_percentile": pct, "atr_percent_of_price": atr},
            "volume": {"recent_5_to_previous_20_ratio": ratio},
            "structure": {"support_zones": [{"distance_percent": zone}], "resistance_zones": []},
            "warnings": [{"code": w} for w in warnings]}


def check(r):
    assert math.isfinite(r["score"]) and 0.0 <= r["score"] <= 100.0
    assert all(0.0 <= v["value"] <= 1.0 for v in r["components"].values())


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_nan_and_infinity_never_reach_the_score(bad):
    clean = score_instrument(primary(), {"agreement": "ALIGNED_BULLISH"}, [], DEFAULT_W, {})
    for field in ("adx", "score", "pct", "ratio", "zone", "atr"):
        r = score_instrument(primary(**{field: bad}), {"agreement": "ALIGNED_BULLISH"}, [], DEFAULT_W, {})
        check(r)
        assert r["score"] < clean["score"]  # invalid input can only lower the score (never maps to 1.0)
        assert any(x.startswith("INVALID_INPUT:") for x in r["quality_penalties"])


def test_components_are_clamped_to_unit_interval():
    r = score_instrument(primary(adx=500, score=99, pct=1e6, ratio=1e9, zone=-50), {"agreement": "ALIGNED_BULLISH"},
                         [], DEFAULT_W, {})
    check(r)
    assert r["components"]["structure"]["value"] == 1.0  # negative distance = at the zone, not 148 points
    r = score_instrument(primary(adx=-500, score=-99, pct=-1e6, ratio=-1e9), {}, [], DEFAULT_W, {})
    check(r)


@pytest.mark.parametrize("weights", [
    {}, {"structure": 1.0}, {**DEFAULT_W, "profit": 1.0}, {k: 0.0 for k in COMPONENTS},
    {**DEFAULT_W, "structure": -1.0}, {**DEFAULT_W, "structure": math.nan}, {**DEFAULT_W, "structure": math.inf},
    {**DEFAULT_W, "structure": "1"}, None,
])
def test_invalid_weights_raise_a_clear_value_error(weights):
    with pytest.raises(ValueError, match="weight"):
        validate_weights(weights)
    with pytest.raises(ValueError):
        score_instrument(primary(), {}, [], weights, {})


def test_unknown_quality_warnings_lower_the_score_and_harmless_ones_do_not():
    base = score_instrument(primary(), {}, [], DEFAULT_W, {})
    unknown = score_instrument(primary(warnings=["SOMETHING_NEW"]), {}, [], DEFAULT_W, {})
    assert unknown["score"] < base["score"] and "UNRECOGNISED_WARNING:SOMETHING_NEW" in unknown["quality_penalties"]
    for code in ("ZERO_VOLUME_CANDLES", "INVALID_CANDLES", "DUPLICATE_CANDLES", "CANDLES_IN_FUTURE"):
        r = score_instrument(primary(warnings=[code]), {}, [], DEFAULT_W, {})
        assert r["score"] < base["score"] and code in r["quality_penalties"]
    harmless = score_instrument(primary(warnings=["RSI_UNDEFINED", "UNCLOSED_CANDLES_EXCLUDED"]), {}, [], DEFAULT_W, {})
    assert harmless["score"] == base["score"] and harmless["quality_penalties"] == []


def test_ranking_fuzz_with_garbage_inputs():
    rng = random.Random(7)
    pool = [None, math.nan, math.inf, -math.inf, -1e300, 1e300, -5, 0, 0.5, 3, 100, True, "x"]
    for _ in range(3000):
        p = primary(*(rng.choice(pool) for _ in range(6)),
                    warnings=rng.sample(["MISSING_CANDLES", "PARTIAL_HISTORY", "NEW_CODE", "RSI_UNDEFINED"], 2))
        r = score_instrument(p, {"agreement": rng.choice(["MIXED", "ALIGNED_BEARISH", None])}, [], DEFAULT_W,
                             {"4h": {"freshness": {"status": rng.choice(["STALE", "FRESH"])}}})
        check(r)


# ------------------------------------------------------------------ universe refresh cooldown

def test_forced_universe_refresh_has_a_cooldown():
    t = [0.0]
    ad = ScanAdapter([c("A1-USDT-SWAP")])
    u = UniverseService(ad, 3600, monotonic=lambda: t[0], refresh_cooldown_seconds=300)
    u.get(refresh=True)  # nothing cached yet: allowed
    t[0] = 10.0
    with pytest.raises(RefreshCooldownError) as exc:
        u.get(refresh=True)
    assert 289 <= exc.value.retry_after <= 290 and ad.list_calls == 1
    assert u.get() is not None and ad.list_calls == 1  # cached reads are unaffected
    t[0] = 400.0
    u.get(refresh=True)
    assert ad.list_calls == 2 and u.refresh_retry_after() == 300


def test_scan_with_refresh_during_cooldown_uses_the_cached_list(stream_engine):
    seed(stream_engine, "UPP-USDT-SWAP", trend_closes(700, 1.0), H1)
    ad = ScanAdapter([c("UPP-USDT-SWAP")])
    s = make_settings(scanner_timeframes=["1h"])
    svc = ScannerService(settings=s, engine=stream_engine, adapter=ad, clock=lambda: NOW)
    svc.universe.get(refresh=True)
    out = asyncio.run(svc.run_to_completion(scan_params(s), refresh_universe=True))
    assert out["status"] == "completed" and ad.list_calls == 1
    assert "cooldown" in out["summary"]["universe_note"]


# ------------------------------------------------------------------ shared HTTP layer

def _adapter(handler, **kw):
    from tests.test_market_adapter import make_adapter

    return make_adapter(handler, **kw)


def test_http_layer_sends_nothing_after_cancellation():
    calls = []
    ad = _adapter(lambda req: (calls.append(req), httpx.Response(200, json=[]))[1])
    tok = CancelToken()
    tok.cancel("test")
    with cancellation_scope(tok), pytest.raises(OperationCancelled):
        ad._get_json("/fapi/v1/time", None)
    assert calls == []
    assert ad._get_json("/fapi/v1/time", None) == []  # without a token: unchanged behaviour


def test_http_layer_drops_a_response_that_arrives_after_cancellation():
    tok = CancelToken()

    def handler(req):
        tok.cancel("cancelled while the request was in flight")
        return httpx.Response(200, json=[1])

    ad = _adapter(handler)
    with cancellation_scope(tok), pytest.raises(OperationCancelled):
        ad._get_json("/fapi/v1/time", None)


def test_retry_backoff_sleep_is_interrupted_by_cancellation():
    ad = _adapter(lambda req: httpx.Response(500), max_retries=5, backoff_base_seconds=20.0)
    ad._sleep = time.sleep  # real sleep: would wait 20 s before the first retry
    tok = CancelToken()
    threading.Timer(0.2, tok.cancel, args=("stop",)).start()
    t0 = time.monotonic()
    with cancellation_scope(tok), pytest.raises(OperationCancelled):
        ad._get_json("/fapi/v1/time", None)
    assert time.monotonic() - t0 < 2


def test_child_token_follows_its_parent():
    parent = CancelToken()
    child = CancelToken(parent)
    assert not child.is_cancelled()
    parent.cancel("scan_timeout")
    assert child.is_cancelled() and child.reason == "scan_timeout"
    other = CancelToken(CancelToken())
    other.cancel("instrument_timeout")
    assert other.reason == "instrument_timeout"
