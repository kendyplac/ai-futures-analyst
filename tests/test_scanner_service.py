"""Scanner service end to end on a real database with a fake exchange (synthetic data only)."""

import asyncio
import threading
import time

import pytest

from app.market_data.errors import ExchangeError, FailureCategory
from app.scanner.service import ScanBusyError, ScanCooldownError, ScannerService, scan_params
from tests.scanner_helpers import (
    H1,
    H4,
    INVALID_CONTRACTS,
    NOW,
    ScanAdapter,
    c,
    flat_closes,
    make_service,
    make_settings,
    run_scan,
    seed,
    timedelta,
    trend_closes,
)

UP, DOWN, FLAT = "UPP-USDT-SWAP", "DWN-USDT-SWAP", "FLT-USDT-SWAP"


def seed_full(engine, symbol, closes_1h, closes_4h=None):
    seed(engine, symbol, closes_1h, H1)
    seed(engine, symbol, closes_4h if closes_4h is not None else closes_1h, H4)  # full history: converged


def by_symbol(engine, svc):
    run = svc.runs.latest(svc.exchange, completed_only=True)
    return run, {r["instrument"]: r for r in run.results}


def test_full_scan_candidates_exclusions_and_ranking(stream_engine):
    seed_full(stream_engine, UP, trend_closes(700, 2.0))
    seed_full(stream_engine, DOWN, trend_closes(700, -2.0, base=3000.0))
    seed_full(stream_engine, FLAT, flat_closes(700))
    seed(stream_engine, "STL-USDT-SWAP", trend_closes(700, 1.0), H1, end=NOW - timedelta(hours=10))  # stale
    seed(stream_engine, "SHT-USDT-SWAP", trend_closes(120, 1.0), H1)  # too short
    contracts = [c(s) for s in (UP, DOWN, FLAT, "STL-USDT-SWAP", "SHT-USDT-SWAP", "NOD-USDT-SWAP")] + INVALID_CONTRACTS
    svc, s = make_service(stream_engine, ScanAdapter(contracts))
    out = run_scan(svc, s)
    assert out["status"] == "completed"
    run, res = by_symbol(stream_engine, svc)
    sm = run.summary
    assert sm["instruments_discovered"] == 14 and sm["instruments_eligible"] == 6 and sm["instruments_selected"] == 6
    assert sm["instruments_candidates"] == 3 and sm["instruments_excluded"] == 3 and sm["instruments_with_errors"] == 0
    assert res["STL-USDT-SWAP"]["exclusion_reasons"][0].startswith("stale_data(1h: ")
    assert res["SHT-USDT-SWAP"]["exclusion_reasons"][0] == "insufficient_history(1h: 120 < 200)"
    assert res["NOD-USDT-SWAP"]["exclusion_reasons"] == ["no_data(1h)"]
    for bad in ("STL-USDT-SWAP", "SHT-USDT-SWAP", "NOD-USDT-SWAP"):
        assert res[bad]["score"] is None and res[bad]["rank"] is None  # never ranked
    assert {c_["condition"] for c_ in res[UP]["conditions"]} >= {"BULLISH_TREND", "TIMEFRAMES_ALIGNED"}
    assert {c_["condition"] for c_ in res[DOWN]["conditions"]} >= {"BEARISH_TREND"}
    ranks = sorted((r["rank"], r["instrument"]) for r in res.values() if r["rank"])
    assert [x for _, x in ranks][-1] == FLAT  # sideways market ranks below the trends
    assert res[UP]["score"] == pytest.approx(sum(v["points"] for v in res[UP]["ranking"]["components"].values())
                                             * res[UP]["ranking"]["quality_factor"], abs=0.02)
    assert any("trend_strength" in e for e in res[UP]["explanations"])
    assert sm["top_candidates"][0]["instrument"] in (UP, DOWN) and "not trading signals" in sm["disclaimer"]
    assert sm["data_freshness"]["1h"] == {"FRESH": 4, "STALE": 1, "NO_DATA": 1}


def test_empty_universe_completes(stream_engine):
    svc, s = make_service(stream_engine, ScanAdapter(INVALID_CONTRACTS))
    out = run_scan(svc, s)
    assert out["status"] == "completed" and out["summary"]["instruments_eligible"] == 0
    assert out["summary"]["instruments_candidates"] == 0 and out["summary"]["top_candidates"] == []


def test_rest_fill_within_budget(stream_engine):
    syms = ["F1-USDT-SWAP", "F2-USDT-SWAP", "F3-USDT-SWAP"]
    ad = ScanAdapter([c(x) for x in syms])
    svc, s = make_service(stream_engine, ad, scanner_timeframes=["1h"], scanner_fill_missing=True,
                          scanner_max_fill_series=2, scanner_fill_candles=300, scanner_max_concurrency=1)
    out = run_scan(svc, s)
    _, res = by_symbol(stream_engine, svc)
    assert out["summary"]["rest_filled_series"] == 2
    filled = [x for x in syms if "FILLED_FROM_REST(1h)" in res[x]["warnings"]]
    skipped = [x for x in syms if any(w.startswith("FILL_SKIPPED(1h: budget exhausted") for w in res[x]["warnings"])]
    assert len(filled) == 2 and len(skipped) == 1
    # 300 filled candles < 661 needed for EMA 200: analysed, but only in the separate PRELIMINARY ranking
    assert all(res[x]["status"] == "PRELIMINARY" and res[x]["rank"] is None and res[x]["preliminary_rank"] >= 1
               and res[x]["preliminary_reasons"][0] == "partial_history(1h: 300 < 661 candles)" for x in filled)
    assert res[skipped[0]]["exclusion_reasons"] == ["no_data(1h)"]


@pytest.mark.parametrize("category", [FailureCategory.RATE_LIMITED, FailureCategory.TIMEOUT])
def test_exchange_errors_during_fill_are_partial_failures(stream_engine, category):
    seed(stream_engine, UP, trend_closes(700, 2.0), H1)
    ad = ScanAdapter([c(UP), c("NEW-USDT-SWAP")], candle_error=ExchangeError(category))
    svc, s = make_service(stream_engine, ad, scanner_timeframes=["1h"], scanner_fill_missing=True)
    out = run_scan(svc, s)
    _, res = by_symbol(stream_engine, svc)
    assert out["status"] == "completed"
    assert f"FILL_FAILED(1h: {category.value})" in res["NEW-USDT-SWAP"]["warnings"]
    assert res["NEW-USDT-SWAP"]["status"] == "EXCLUDED" and res[UP]["status"] == "CANDIDATE"


def test_regional_block_stops_all_further_fills(stream_engine):
    syms = [f"R{i}-USDT-SWAP" for i in range(4)]
    ad = ScanAdapter([c(x) for x in syms], candle_error=ExchangeError(FailureCategory.REGIONAL_RESTRICTION))
    svc, s = make_service(stream_engine, ad, scanner_timeframes=["1h"], scanner_fill_missing=True, scanner_max_concurrency=1)
    out = run_scan(svc, s)
    assert out["summary"]["rest_fill_blocked"] == "regional_restriction" and out["summary"]["rest_filled_series"] == 1
    _, res = by_symbol(stream_engine, svc)
    assert sum(any(w.startswith("FILL_SKIPPED(1h: blocked") for w in res[x]["warnings"]) for x in syms) == 3


def test_universe_failure_fails_the_run_and_releases_the_lock(stream_engine):
    ad = ScanAdapter([c(UP)], fail_on=ExchangeError(FailureCategory.NETWORK))
    svc, s = make_service(stream_engine, ad)
    out = run_scan(svc, s)
    assert out["status"] == "failed" and out["error"] == "exchange error: network"
    ad.fail_on = None
    assert run_scan(svc, s)["status"] == "completed"  # lock and busy flag were released


def test_filters_lists_liquidity_volatility_conditions_and_max_symbols(stream_engine):
    for i, sym in enumerate(("L1-USDT-SWAP", "L2-USDT-SWAP", "L3-USDT-SWAP", "L4-USDT-SWAP")):
        seed(stream_engine, sym, trend_closes(700, 1.0 + i), H1)
    tick = {"L1-USDT-SWAP": (1.0, 100), "L2-USDT-SWAP": (1.0, 5000), "L3-USDT-SWAP": (1.0, 3000)}  # L4 unknown
    ad = ScanAdapter([c(x) for x in ("L1-USDT-SWAP", "L2-USDT-SWAP", "L3-USDT-SWAP", "L4-USDT-SWAP")], tickers=tick)
    svc, s = make_service(stream_engine, ad, scanner_timeframes=["1h"])
    run_scan(svc, s, min_quote_volume_24h=1000, max_symbols=1)
    _, res = by_symbol(stream_engine, svc)
    assert res["L1-USDT-SWAP"]["exclusion_reasons"][0].startswith("below_min_quote_volume_24h(100 < 1000)")
    assert res["L4-USDT-SWAP"]["exclusion_reasons"] == ["liquidity_unknown"]
    assert res["L2-USDT-SWAP"]["status"] == "CANDIDATE"  # most liquid first
    assert res["L3-USDT-SWAP"]["status"] == "NOT_SELECTED" and res["L3-USDT-SWAP"]["exclusion_reasons"] == ["over_max_symbols(1)"]
    run_scan(svc, s, include_symbols=["L1-USDT-SWAP", "L2-USDT-SWAP"], exclude_symbols=["L2-USDT-SWAP"])
    _, res = by_symbol(stream_engine, svc)
    assert res["L2-USDT-SWAP"]["exclusion_reasons"] == ["in_exclude_list"] and "L3-USDT-SWAP" not in res
    assert res["L1-USDT-SWAP"]["status"] == "CANDIDATE"
    run_scan(svc, s, min_atr_percent=50.0)
    _, res = by_symbol(stream_engine, svc)
    assert all(r["exclusion_reasons"][0].startswith("volatility_below_min") for r in res.values())
    run_scan(svc, s, allowed_conditions=["RECENT_BREAKOUT_DOWN"])
    _, res = by_symbol(stream_engine, svc)
    assert all(r["exclusion_reasons"][0].startswith("no_allowed_condition") for r in res.values())


# -------------------------------------------------------------- concurrency / control

class SlowService(ScannerService):
    delay = 0.2

    def _analyse_instrument(self, inst, p, now, budget):
        time.sleep(self.delay)
        return super()._analyse_instrument(inst, p, now, budget)


def slow_service(engine, n=6, **kw):
    ad = ScanAdapter([c(f"S{i}-USDT-SWAP") for i in range(n)])
    s = make_settings(scanner_timeframes=["1h"], **kw)
    return SlowService(settings=s, engine=engine, adapter=ad, clock=lambda: NOW), s


def test_concurrent_scans_are_rejected_in_process_and_across_processes(stream_engine):
    async def main():
        svc, s = slow_service(stream_engine)
        await svc.start(scan_params(s), manual=False)
        with pytest.raises(ScanBusyError):
            await svc.start(scan_params(s), manual=False)
        other, _ = slow_service(stream_engine)  # a second instance sharing the database
        with pytest.raises(ScanBusyError, match="another process"):
            await other.start(scan_params(s), manual=False)
        await svc.wait()
        await other.start(scan_params(s), manual=False)  # free again afterwards
        await other.wait()

    asyncio.run(main())


def test_manual_cooldown(stream_engine):
    async def main():
        svc, s = slow_service(stream_engine, n=1, scanner_min_run_interval_seconds=600)
        await svc.start(scan_params(s))
        await svc.wait()
        with pytest.raises(ScanCooldownError) as exc:
            await svc.start(scan_params(s))
        assert exc.value.retry_after > 500

    asyncio.run(main())


def test_cancellation_mid_scan(stream_engine):
    async def main():
        svc, s = slow_service(stream_engine, n=12, scanner_max_concurrency=1)
        run_id = await svc.start(scan_params(s), manual=False)
        while svc.state.done < 2:
            await asyncio.sleep(0.02)
        assert svc.request_cancel()
        await svc.wait()
        run = svc.runs.get(run_id)
        assert run.status == "cancelled" and run.summary["cancelled"] is True
        skipped = [r for r in run.results if r["exclusion_reasons"] == ["scan_cancelled_before_analysis"]]
        assert 1 <= len(skipped) <= 10 and svc.state.status == "idle"
        assert not svc.request_cancel()  # nothing running any more

    asyncio.run(main())


def test_instrument_timeout_is_an_error_not_a_crash(stream_engine):
    svc, s = slow_service(stream_engine, n=2, scanner_instrument_timeout_seconds=0.05)
    svc.delay = 0.3
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    assert out["status"] == "completed" and out["summary"]["instruments_with_errors"] == 2
    run = svc.runs.latest(svc.exchange)
    assert all(r["error"].startswith("instrument timeout") for r in run.results)


def test_scan_timeout_marks_run_failed(stream_engine):
    svc, s = slow_service(stream_engine, n=4, scanner_max_concurrency=1, scanner_scan_timeout_seconds=0.1)
    out = asyncio.run(svc.run_to_completion(scan_params(s)))
    assert out["status"] == "failed" and out["error"].startswith("scan timeout")


def test_concurrency_is_bounded(stream_engine):
    active, peak, lock = [0], [0], threading.Lock()

    class Counting(ScannerService):
        def _analyse_instrument(self, inst, p, now, budget):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return self._excluded_result(inst, now, ["test"])

    ad = ScanAdapter([c(f"C{i}-USDT-SWAP") for i in range(20)])
    s = make_settings(scanner_timeframes=["1h"], scanner_max_concurrency=3)
    svc = Counting(settings=s, engine=stream_engine, adapter=ad, clock=lambda: NOW)
    asyncio.run(svc.run_to_completion(scan_params(s)))
    assert peak[0] == 3


def test_runs_are_pruned_but_market_data_untouched(stream_engine):
    from app.market_data.repository import CandleRepository

    seed(stream_engine, UP, trend_closes(300, 1.0), H1)
    svc, s = make_service(stream_engine, ScanAdapter([c(UP)]), scanner_keep_runs=2, scanner_timeframes=["1h"])
    for _ in range(4):
        run_scan(svc, s)
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from app.database.models import ScannerRun
    with Session(stream_engine) as sess:
        assert sess.scalar(select(func.count()).select_from(ScannerRun)) == 2
    assert len(CandleRepository(stream_engine).get_candles("okx", UP, H1, limit=1000)) == 300


def test_scan_params_validation():
    s = make_settings()
    with pytest.raises(ValueError):
        scan_params(s, bogus=1)
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        scan_params(s, timeframes=["1h"], primary_timeframe="4h")
    assert scan_params(s, max_symbols=7)["max_symbols"] == 7


def test_performance_synthetic_universe(stream_engine):
    """60 instruments x 250 stored 1h candles: measure the real analysis path."""
    syms = [f"P{i:02d}-USDT-SWAP" for i in range(60)]
    for i, sym in enumerate(syms):
        seed(stream_engine, sym, trend_closes(250, 0.5 + (i % 5) * 0.3, wave=4 + i % 7), H1)
    svc, s = make_service(stream_engine, ScanAdapter([c(x) for x in syms]), scanner_timeframes=["1h"],
                          scanner_max_concurrency=4, scanner_max_symbols=60)
    t0 = time.perf_counter()
    out = run_scan(svc, s)
    took = time.perf_counter() - t0
    assert out["status"] == "completed" and out["summary"]["instruments_analyzed"] == 60
    sm = out["summary"]
    assert sm["instruments_candidates"] + sm["instruments_preliminary"] + sm["instruments_excluded"] == 60
    assert sm["instruments_candidates"] == 0  # 250 candles: never in the main ranking
    print(f"\nPERF: 60 instruments x 1 timeframe x 250 candles in {took:.2f}s")
    assert took < 120  # generous bound; real timing is printed
