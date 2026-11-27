"""Market structure, trend/volatility/volume classification and multi-timeframe logic (synthetic data)."""

from datetime import UTC, datetime, timedelta

import pytest

from app.market_data.timeframes import Timeframe
from app.technical_analysis import structure as st
from app.technical_analysis.engine import analyze_series, classify_trend
from app.technical_analysis.mtf import compare_timeframes
from app.technical_analysis.series import build_series
from tests.ta_helpers import candles_from_closes, flat_closes, now_after, trend_closes

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def times(n):
    return [T0 + timedelta(hours=i) for i in range(n)]


def analyse(closes, tf=Timeframe.H1, **kw):
    cs = candles_from_closes(closes, tf, **kw)
    return analyze_series(build_series(cs, tf), now_after(cs))


# ------------------------------------------------------------------ pivots / swings

def test_pivots_are_confirmed_fractals():
    high = [1, 2, 5, 2, 1, 1, 1, 3, 9, 3, 2, 2, 2]
    low = [h - 0.5 for h in high]
    piv = st.find_pivots([float(x) for x in high], [float(x) for x in low], times(len(high)), k=2)
    highs = [(p.index, p.price) for p in piv if p.kind == "high"]
    assert highs == [(2, 5.0), (8, 9.0)]
    # a peak inside the last k bars is not confirmed yet
    assert all(p.index <= len(high) - 3 for p in piv)


def test_swing_structure_classifications():
    def pv(kind, prices):
        return [st.Pivot(i, T0 + timedelta(hours=i), p, kind) for i, p in enumerate(prices)]

    up = st.swing_structure(pv("high", [10, 12]) + pv("low", [5, 7]), tolerance=0.1)
    assert (up["highs"], up["lows"], up["structure"]) == ("HIGHER_HIGHS", "HIGHER_LOWS", "UPTREND")
    down = st.swing_structure(pv("high", [12, 10]) + pv("low", [7, 5]), 0.1)
    assert down["structure"] == "DOWNTREND"
    assert st.swing_structure(pv("high", [12, 10]) + pv("low", [5, 7]), 0.1)["structure"] == "CONTRACTING"
    assert st.swing_structure(pv("high", [10, 12]) + pv("low", [7, 5]), 0.1)["structure"] == "EXPANDING"
    eq = st.swing_structure(pv("high", [10, 10.05]) + pv("low", [5, 7]), 0.1)
    assert eq["highs"] == "EQUAL_HIGHS" and eq["structure"] == "RANGE"
    assert st.swing_structure(pv("high", [10]), 0.1)["structure"] == "INSUFFICIENT_DATA"


# ------------------------------------------------------------------ zones / events

def test_zones_cluster_repeated_reactions_and_split_by_side():
    piv = [st.Pivot(i, T0 + timedelta(hours=i), p, "high" if p > 100 else "low")
           for i, p in enumerate([110.0, 110.2, 109.9, 90.0, 90.3, 120.0])]
    z = st.zones(piv, last_close=100.0, atr_value=1.0)  # tolerance 0.5 -> max zone width 1.0
    res = z["resistance"]
    assert res[0]["low"] == 109.9 and res[0]["high"] == 110.2 and res[0]["touches"] == 3
    assert res[1]["low"] == 120.0 and res[1]["touches"] == 1
    assert z["support"][0]["touches"] == 2 and z["support"][0]["high"] == 90.3
    assert res[0]["distance_percent"] == pytest.approx(9.9)


def test_zone_width_is_bounded_no_chaining():
    piv = [st.Pivot(i, T0 + timedelta(hours=i), 100.0 + 0.4 * i, "high") for i in range(10)]  # 100 .. 103.6
    z = st.zones(piv, last_close=90.0, atr_value=1.0)
    assert all(zz["high"] - zz["low"] <= 1.0 + 1e-9 for zz in z["resistance"])


def test_breakout_event_is_descriptive_and_volume_flagged():
    closes = flat_closes(60) + [1010.0]
    vols = [100.0] * 60 + [400.0]
    cs = candles_from_closes(closes, volumes=vols)
    r = analyze_series(build_series(cs, Timeframe.H1), now_after(cs))
    ev = r["structure"]["events"]
    assert ev and ev[-1]["type"] == "CLOSE_ABOVE_RECENT_RANGE" and ev[-1]["volume_above_average"] is True
    assert "signal" not in str(ev).lower()


def test_no_event_inside_range():
    r = analyse(flat_closes(80))
    assert r["structure"]["events"] == []


# ------------------------------------------------------------- classifications

def test_bullish_and_bearish_trend_classification():
    up = analyse(trend_closes(300, 2.0))
    assert up["trend"]["classification"] == "BULLISH_TREND" and up["structure"]["structure"] == "UPTREND"
    assert up["trend"]["votes"] == {"ema_alignment": 1, "price_vs_long_ema": 1, "swing_structure": 1}
    down = analyse(trend_closes(300, -2.0, base=2000.0))
    assert down["trend"]["classification"] == "BEARISH_TREND" and down["structure"]["structure"] == "DOWNTREND"
    assert "BULLISH_TREND" in up["states"] and "BEARISH_TREND" in down["states"]


def test_sideways_market_and_consolidation():
    r = analyse(flat_closes(300))
    assert r["trend"]["classification"] == "SIDEWAYS"
    assert r["trend"]["strength"]["category"] == "WEAK_OR_ABSENT"


def test_classify_trend_rules():
    assert classify_trend(100, None, None, None, None, "UPTREND")["classification"] == "INSUFFICIENT_DATA"
    assert classify_trend(110, 105, 100, 95, 30, "UPTREND")["classification"] == "BULLISH_TREND"
    weak = classify_trend(110, 105, 100, 95, 15, "UPTREND")
    assert weak["classification"] == "SIDEWAYS" and "ADX" in weak["reason"]
    no200 = classify_trend(110, 105, 100, None, 30, "UPTREND")
    assert no200["classification"] == "BULLISH_TREND" and no200["long_ema_used"] == "ema_50"
    # +1 +1 -1 = 1 < 2: one contradicting vote is enough to withhold a trend label (conservative)
    assert classify_trend(110, 105, 100, 95, 30, "DOWNTREND")["classification"] == "SIDEWAYS"
    assert classify_trend(110, 105, 100, 95, 30, "RANGE")["classification"] == "BULLISH_TREND"  # +1 +1 0
    assert classify_trend(99, 105, 100, 101, 30, "DOWNTREND")["classification"] == "BEARISH_TREND"  # 0 -1 -1


def test_volatility_high_and_low_states():
    calm_then_wild = flat_closes(200, wave=1.0) + [1000 + (25 if i % 2 else -25) for i in range(20)]
    assert analyse(calm_then_wild)["volatility"]["state"] == "HIGH_VOLATILITY"
    wild_then_calm = [1000 + (25 if i % 2 else -25) for i in range(200)] + flat_closes(30, wave=0.5)
    r = analyse(wild_then_calm, spread=0.05)
    assert r["volatility"]["state"] == "LOW_VOLATILITY" and "LOW_VOLATILITY" in r["states"]


def test_volume_expansion_and_contraction():
    closes = flat_closes(120)
    exp = analyse(closes, volumes=[100.0] * 115 + [400.0] * 5)
    assert exp["volume"]["state"] == "VOLUME_EXPANSION" and exp["volume"]["recent_5_to_previous_20_ratio"] == pytest.approx(4.0)
    con = analyse(closes, volumes=[100.0] * 115 + [20.0] * 5)
    assert con["volume"]["state"] == "VOLUME_CONTRACTION"


# ---------------------------------------------------------------- multi-timeframe

def _tf(cls, vol=None):
    return {"trend": {"classification": cls}, "volatility": {"realized_volatility_annualized": vol}}


def test_mtf_agreement_and_conflict():
    assert compare_timeframes({"1h": _tf("BULLISH_TREND"), "4h": _tf("BULLISH_TREND"), "1d": _tf("BULLISH_TREND")})["agreement"] == "ALIGNED_BULLISH"
    assert compare_timeframes({"1h": _tf("BEARISH_TREND"), "1d": _tf("BEARISH_TREND")})["agreement"] == "ALIGNED_BEARISH"
    assert compare_timeframes({"1h": _tf("BULLISH_TREND"), "1d": _tf("BEARISH_TREND")})["agreement"] == "CONFLICTING"
    assert compare_timeframes({"1h": _tf("BULLISH_TREND"), "1d": _tf("SIDEWAYS")})["agreement"] == "MIXED"
    assert compare_timeframes({"1h": _tf("SIDEWAYS"), "4h": _tf("SIDEWAYS")})["agreement"] == "ALIGNED_SIDEWAYS"


def test_mtf_excludes_insufficient_timeframes_and_orders_by_duration():
    r = compare_timeframes({"1d": _tf("INSUFFICIENT_DATA"), "1h": _tf("BULLISH_TREND"), "4h": _tf("BULLISH_TREND")})
    assert r["agreement"] == "ALIGNED_BULLISH" and r["timeframes_excluded"] == ["1d"]
    assert list(r["trend_by_timeframe"]) == ["1h", "4h", "1d"]
    assert compare_timeframes({"1h": _tf("BULLISH_TREND"), "1d": {}})["agreement"] == "INSUFFICIENT_DATA"
    assert "not evidence of future price movement" in r["note"]


def test_mtf_volatility_comparison():
    r = compare_timeframes({"15m": _tf("SIDEWAYS", 0.9), "1d": _tf("SIDEWAYS", 0.5)})["volatility_comparison"]
    assert r["state"] == "SHORT_TERM_ELEVATED" and r["ratio"] == pytest.approx(1.8)
    assert compare_timeframes({"15m": _tf("SIDEWAYS", 0.3), "1d": _tf("SIDEWAYS", 0.5)})["volatility_comparison"]["state"] == "SHORT_TERM_SUBDUED"
    assert compare_timeframes({"15m": _tf("SIDEWAYS", 0.5)})["volatility_comparison"]["state"] == "INSUFFICIENT_DATA"
