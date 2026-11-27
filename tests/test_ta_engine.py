"""Engine: data quality, insufficient/stale data, database integration and API (synthetic data)."""

import json
import math
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.database import get_engine
from app.main import app
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.technical_analysis.engine import DISCLAIMER, AnalysisEngine, analyze_series
from app.technical_analysis.series import build_series
from tests.ta_helpers import candles_from_closes, flat_closes, now_after, trend_closes

TF = Timeframe.H1


def codes(result):
    return {w["code"] for w in result["warnings"]}


# ---------------------------------------------------------------- data quality

def test_duplicates_are_removed_and_reported():
    cs = candles_from_closes(flat_closes(60))
    s = build_series(cs + cs[-5:], TF)
    assert len(s) == 60 and s.duplicates_removed == 5
    assert "DUPLICATE_CANDLES" in {w.code for w in s.warnings}


@pytest.mark.parametrize("field,value", [
    ("close", Decimal("NaN")), ("high", Decimal("Infinity")), ("low", Decimal("-5")),
    ("volume", Decimal("-1")), ("high", Decimal("1")),  # high below low/close
])
def test_invalid_values_are_excluded_not_repaired(field, value):
    cs = candles_from_closes(flat_closes(60))
    cs[30] = replace(cs[30], **{field: value})
    s = build_series(cs, TF, contiguous_only=False)
    assert len(s) == 59 and s.invalid_removed == 1
    assert all(math.isfinite(x) for x in s.close + s.high + s.low + s.volume)
    w = {x.code for x in s.warnings}
    assert "INVALID_CANDLES" in w and "MISSING_CANDLES" in w  # the hole it leaves is also reported
    # default: only the contiguous part after the hole is analysed
    d = build_series(cs, TF)
    assert len(d) == 29 and d.excluded_before_last_gap == 30 and d.open_time[0] == cs[31].open_time


def test_missing_candles_detected():
    cs = candles_from_closes(flat_closes(100))
    s = build_series(cs[:40] + cs[45:], TF)
    assert s.missing_candles == 5 and s.gaps[0]["missing"] == 5
    r = analyze_series(s, now_after(cs))
    assert "MISSING_CANDLES" in codes(r) and r["data_quality"]["missing_candles"] == 5


def test_zero_volume_is_reported_and_never_divided_by():
    cs = candles_from_closes(flat_closes(80), volumes=[0.0] * 80)
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert {"ZERO_VOLUME_CANDLES", "VOLUME_BASELINE_ZERO"} <= codes(r)
    assert r["indicators"]["relative_volume_20"]["value"] is None and r["volume"]["state"] == "UNDEFINED"
    assert r["indicators"]["vwap_session"]["value"] is None


def test_provisional_candles_excluded_by_default():
    cs = candles_from_closes(flat_closes(60))
    cs[-1] = replace(cs[-1], is_final=False)
    assert len(build_series(cs, TF)) == 59
    s = build_series(cs, TF, include_provisional=True)
    assert len(s) == 60 and "PROVISIONAL_CANDLE_INCLUDED" in {w.code for w in s.warnings}


# ------------------------------------------------------- insufficient / partial / stale

def test_no_data():
    r = analyze_series(build_series([], TF), now_after(candles_from_closes([1.0])))
    assert r["status"] == "NO_DATA" and "NO_DATA" in codes(r)


def test_too_few_candles_is_insufficient_without_fake_values():
    cs = candles_from_closes(flat_closes(20))
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["status"] == "INSUFFICIENT_DATA" and r["states"] == ["INSUFFICIENT_DATA"]
    assert "indicators" not in r


def test_partial_history_reports_exact_requirements():
    cs = candles_from_closes(trend_closes(120, 1.0))
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["status"] == "PARTIAL" and {"PARTIAL_HISTORY", "INDICATOR_NOT_CONVERGED"} <= codes(r)
    e200 = r["indicators"]["ema_200"]
    assert e200 == {"value": None, "status": "INSUFFICIENT_DATA", "required_candles": 200,
                    "converged_candles": 661, "available_candles": 120}
    e50 = r["indicators"]["ema_50"]
    assert e50["status"] == "UNSTABLE" and e50["value"] is not None and e50["seed_weight"] > 0.01
    assert r["indicators"]["rsi_14"]["status"] == "OK"  # 120 >= 78
    assert r["trend"]["classification"] == "INSUFFICIENT_DATA"  # unstable EMA 50 is not used


def test_unstable_ema200_falls_back_to_ema50_for_the_trend():
    cs = candles_from_closes(trend_closes(300, 1.0))
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["indicators"]["ema_200"]["status"] == "UNSTABLE" and r["indicators"]["ema_50"]["status"] == "OK"
    assert r["trend"]["classification"] == "BULLISH_TREND" and r["trend"]["long_ema_used"] == "ema_50"


def test_full_history_all_indicators_ok_and_finite():
    cs = candles_from_closes(trend_closes(700, 1.0))
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["status"] == "OK"
    for name, item in r["indicators"].items():
        assert item["status"] == "OK", name
        assert isinstance(item["value"], float) and math.isfinite(item["value"]), name
    json.dumps(r, default=str)  # JSON-compatible


def test_stale_and_fresh():
    cs = candles_from_closes(flat_closes(60))
    fresh = analyze_series(build_series(cs, TF), now_after(cs, 0.5))
    assert fresh["freshness"]["status"] == "FRESH" and "STALE_DATA" not in codes(fresh)
    stale = analyze_series(build_series(cs, TF), now_after(cs, 5))
    assert stale["freshness"]["status"] == "STALE" and "STALE_DATA" in codes(stale)


def test_candles_not_closed_at_analysis_time_are_excluded_even_if_flagged_final():
    """Regression: a final-flagged candle closing after `now` (clock skew / bad row) was used as closed."""
    cs = candles_from_closes(flat_closes(60))
    now = cs[-1].close_time - TF.delta * 2.5  # last 3 candles not closed yet, last 2 not even open
    s = build_series(cs, TF, now=now)
    assert len(s) == 57 and s.unclosed_excluded == 3 and s.close_time[-1] <= now
    assert {"UNCLOSED_CANDLES_EXCLUDED", "CANDLES_IN_FUTURE"} <= {w.code for w in s.warnings}
    inc = build_series(cs, TF, now=now, include_provisional=True)
    assert len(inc) == 60 and inc.provisional_count == 3  # only on explicit request, and flagged


def test_daily_candle_still_open_is_not_used():
    d = candles_from_closes(trend_closes(100, 1.0), Timeframe.D1)
    now = d[-1].close_time - timedelta(hours=6)  # stored as final, 6 h before it really closes
    r = analyze_series(build_series(d, Timeframe.D1, now=now), now)
    assert r["candle_count"] == 99 and r["last_open_time"] == d[-2].open_time
    assert "UNCLOSED_CANDLES_EXCLUDED" in codes(r)


def test_direct_analyze_series_call_flags_an_unclosed_last_candle():
    cs = candles_from_closes(flat_closes(60))
    r = analyze_series(build_series(cs, TF), cs[-1].close_time - TF.delta * 0.5)
    assert "UNCLOSED_LAST_CANDLE" in codes(r)


def test_vwap_not_applicable_on_daily_and_partial_session_flag():
    d = candles_from_closes(flat_closes(60), Timeframe.D1)
    assert analyze_series(build_series(d, Timeframe.D1), now_after(d))["indicators"]["vwap_session"]["status"] == "NOT_APPLICABLE"
    h = candles_from_closes(flat_closes(40), Timeframe.M5)  # 40 x 5m = same UTC day, window starts 00:00
    assert analyze_series(build_series(h, Timeframe.M5), now_after(h))["indicators"]["vwap_session"]["status"] == "OK"
    late = candles_from_closes(flat_closes(40), Timeframe.M5, start=h[0].open_time + timedelta(hours=3))
    assert analyze_series(build_series(late, Timeframe.M5), now_after(late))["indicators"]["vwap_session"]["status"] == "PARTIAL_SESSION"


def test_rsi_undefined_on_perfectly_flat_prices_is_reported():
    cs = candles_from_closes([1000.0] * 60, spread=0.5)
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["indicators"]["rsi_14"]["status"] == "UNDEFINED" and "RSI_UNDEFINED" in codes(r)


# ------------------------------------------------------------------ database

def store(engine, closes, tf, **kw):
    cs = candles_from_closes(closes, tf, **kw)
    CandleRepository(engine).save_candles(cs, include_provisional=True)
    return cs


def test_unclosed_candle_in_database_is_excluded(engine):
    cs = store(engine, flat_closes(80), TF)
    clock = lambda: cs[-1].close_time - TF.delta * 0.5  # noqa: E731 - last stored candle still open
    r = AnalysisEngine(CandleRepository(engine), clock).analyze("okx", "SYN-USDT-SWAP", [TF])
    tf = r["timeframes"]["1h"]
    assert tf["candle_count"] == 79 and tf["data_quality"]["unclosed_excluded"] == 1


def test_engine_reads_stored_candles_multi_timeframe(engine):
    h1 = store(engine, trend_closes(700, 1.0), Timeframe.H1)
    end = h1[-1].open_time + Timeframe.H1.delta
    store(engine, trend_closes(200, 4.0), Timeframe.H4, start=end - Timeframe.H4.delta * 200)  # ends with 1h
    store(engine, trend_closes(200, -20.0, base=9000.0), Timeframe.D1, start=Timeframe.D1.floor(end - timedelta(days=500)))  # old
    clock = lambda: now_after(h1)  # noqa: E731
    r = AnalysisEngine(CandleRepository(engine), clock).analyze("okx", "SYN-USDT-SWAP", [Timeframe.H1, Timeframe.H4, Timeframe.D1, Timeframe.M5])
    assert r["timeframes"]["1h"]["candle_count"] == 700 and r["timeframes"]["1h"]["status"] == "OK"
    assert r["timeframes"]["5m"]["status"] == "NO_DATA"
    assert r["timeframes"]["1d"]["freshness"]["status"] == "STALE" and r["stale_timeframes"] == ["1d"]
    assert r["timeframes"]["1d"]["trend"]["classification"] == "BEARISH_TREND"
    mtf = r["multi_timeframe"]
    # the stale bearish daily state is NOT compared with the current hourly/4h states
    assert mtf["agreement"] == "ALIGNED_BULLISH" and mtf["excluded_reasons"]["1d"] == "STALE_DATA"
    assert r["calculation_status"] == "PARTIAL"
    assert r["sources"] == ["synthetic_test_fixture"] and r["disclaimer"] == DISCLAIMER


def test_engine_respects_candle_limit_and_excludes_provisional(engine):
    cs = store(engine, flat_closes(120), TF)
    CandleRepository(engine).save_candles([replace(cs[-1], open_time=cs[-1].open_time + TF.delta,
                                                   close_time=cs[-1].close_time + TF.delta, is_final=False)],
                                          include_provisional=True)
    eng = AnalysisEngine(CandleRepository(engine), lambda: now_after(cs))
    assert eng.analyze("okx", "SYN-USDT-SWAP", [TF], candles=50)["timeframes"]["1h"]["candle_count"] == 50
    assert eng.analyze("okx", "SYN-USDT-SWAP", [TF])["timeframes"]["1h"]["candle_count"] == 120
    inc = eng.analyze("okx", "SYN-USDT-SWAP", [TF], include_provisional=True)
    assert inc["timeframes"]["1h"]["candle_count"] == 121 and inc["uses_provisional_candles"] is True


def test_engine_is_read_only(engine):
    store(engine, flat_closes(80), TF)
    repo = CandleRepository(engine)
    before = [(c.open_time, c.close) for c in repo.get_candles("okx", "SYN-USDT-SWAP", TF, limit=500)]
    AnalysisEngine(repo).analyze("okx", "SYN-USDT-SWAP", list(Timeframe))
    assert [(c.open_time, c.close) for c in repo.get_candles("okx", "SYN-USDT-SWAP", TF, limit=500)] == before


def test_calculation_error_is_reported_per_timeframe(engine, monkeypatch):
    store(engine, flat_closes(80), TF)
    import app.technical_analysis.engine as eng_mod

    def boom(*a, **k):
        raise ZeroDivisionError("synthetic failure")

    monkeypatch.setattr(eng_mod, "analyze_series", boom)
    r = AnalysisEngine(CandleRepository(engine)).analyze("okx", "SYN-USDT-SWAP", [TF])
    assert r["timeframes"]["1h"]["status"] == "ERROR" and r["calculation_status"] == "ERROR"
    assert "ZeroDivisionError" in r["timeframes"]["1h"]["error"]


# ----------------------------------------------------------------------- API

@pytest.fixture
def client(engine):
    app.dependency_overrides[get_engine] = lambda: engine
    yield TestClient(app), engine
    app.dependency_overrides.clear()


def test_api_analysis_response(client):
    c, engine = client
    store(engine, trend_closes(300, 1.0), TF)
    r = c.get("/analysis/okx/syn-usdt-swap", params={"timeframes": "1h,4h"})
    assert r.status_code == 200
    body = r.json()
    for key in ("instrument", "exchange", "generated_at", "timeframes_requested", "timeframes_analyzed",
                "candle_count_total", "calculation_status", "timeframes", "multi_timeframe", "warnings", "disclaimer"):
        assert key in body, key
    assert body["instrument"] == "SYN-USDT-SWAP" and body["exchange"] == "okx"
    tf = body["timeframes"]["1h"]
    for key in ("freshness", "trend", "indicators", "volatility", "volume", "structure", "states", "data_quality"):
        assert key in tf, key
    assert tf["trend"]["classification"] == "BULLISH_TREND"
    assert body["timeframes"]["4h"]["status"] == "NO_DATA"
    assert set(tf["indicators"]) == {"ema_20", "ema_50", "ema_200", "rsi_14", "macd_12_26_9", "atr_14", "adx_14",
                                     "bollinger_20_2", "volume_sma_20", "relative_volume_20", "obv", "vwap_session"}
    assert "not trading signals" in body["disclaimer"]
    text = json.dumps({k: v for k, v in body.items() if k != "disclaimer"}).lower()
    # "signal" only appears as the MACD signal line; no trading vocabulary anywhere
    assert all(w not in text for w in ('"buy"', '"sell"', '"long"', '"short"', "order", "recommend")), text[:200]


def test_api_default_timeframes_and_unknown_symbol(client):
    c, _ = client
    body = c.get("/analysis/okx/NOPE-USDT-SWAP").json()
    assert body["timeframes_requested"] == ["1h", "4h", "1d"]
    assert body["calculation_status"] == "INSUFFICIENT_DATA" and body["timeframes_analyzed"] == []


def test_api_unknown_route_is_404(client):
    c, _ = client
    assert c.get("/analysis/okx").status_code == 404


@pytest.mark.parametrize("path,params", [
    ("/analysis/kraken/BTC-USDT-SWAP", {}),
    ("/analysis/okx/BTC;DROP", {}),
    ("/analysis/okx/BTC-USDT-SWAP", {"timeframes": "2m"}),
    ("/analysis/okx/BTC-USDT-SWAP", {"timeframes": "1h,1h"}),
    ("/analysis/okx/BTC-USDT-SWAP", {"timeframes": ""}),
    ("/analysis/okx/BTC-USDT-SWAP", {"candles": 10}),
    ("/analysis/okx/BTC-USDT-SWAP", {"candles": 5000}),
])
def test_api_validation(client, path, params):
    c, _ = client
    # strictly 422: accepting 404 would also pass if the route were missing (false positive)
    assert c.get(path, params=params).status_code == 422


def test_api_without_database(client):
    c, _ = client
    app.dependency_overrides[get_engine] = lambda: None
    r = c.get("/analysis/okx/BTC-USDT-SWAP")
    assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"


def test_existing_endpoints_still_work(client):
    c, _ = client
    assert c.get("/health").status_code == 200
    assert c.get("/market/candles", params={"symbol": "BTCUSDT", "timeframe": "1h"}).status_code == 200
    assert c.get("/market/stream/status").status_code == 200
