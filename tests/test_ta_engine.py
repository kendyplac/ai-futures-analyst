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
    s = build_series(cs, TF)
    assert len(s) == 59 and s.invalid_removed == 1
    assert all(math.isfinite(x) for x in s.close + s.high + s.low + s.volume)
    w = {x.code for x in s.warnings}
    assert "INVALID_CANDLES" in w and "MISSING_CANDLES" in w  # the hole it leaves is also reported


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
    assert r["status"] == "PARTIAL" and "PARTIAL_HISTORY" in codes(r)
    e200 = r["indicators"]["ema_200"]
    assert e200 == {"value": None, "status": "INSUFFICIENT_DATA", "required_candles": 200, "available_candles": 120}
    assert r["indicators"]["ema_50"]["status"] == "OK" and r["trend"]["long_ema_used"] == "ema_50"


def test_full_history_all_indicators_ok_and_finite():
    cs = candles_from_closes(trend_closes(300, 1.0))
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


def test_candles_in_the_future_are_flagged():
    cs = candles_from_closes(flat_closes(60))
    r = analyze_series(build_series(cs, TF), cs[-1].close_time - TF.delta * 3)
    assert "CANDLES_IN_FUTURE" in codes(r)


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


def test_engine_reads_stored_candles_multi_timeframe(engine):
    h1 = store(engine, trend_closes(300, 1.0), Timeframe.H1)
    store(engine, trend_closes(60, 4.0), Timeframe.H4, start=h1[0].open_time)  # ends 60 h before the clock
    clock = lambda: now_after(h1)  # noqa: E731
    r = AnalysisEngine(CandleRepository(engine), clock).analyze("okx", "SYN-USDT-SWAP", [Timeframe.H1, Timeframe.H4, Timeframe.D1])
    assert r["timeframes"]["1h"]["candle_count"] == 300 and r["timeframes"]["1h"]["status"] == "OK"
    assert r["timeframes"]["1d"]["status"] == "NO_DATA"
    assert r["timeframes_analyzed"] == ["1h", "4h"] and r["calculation_status"] == "PARTIAL"
    assert r["multi_timeframe"]["agreement"] == "ALIGNED_BULLISH"
    assert r["sources"] == ["synthetic_test_fixture"] and r["disclaimer"] == DISCLAIMER
    assert r["timeframes"]["4h"]["freshness"]["status"] == "STALE"  # 4h series ends long before the clock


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
    assert c.get(path, params=params).status_code in (404, 422)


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
