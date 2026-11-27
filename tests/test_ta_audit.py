"""Regression tests from the Stage 5 audit (look-ahead, unclosed candles, gaps, convergence, MTF, UTC)."""

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.market_data.timeframes import Timeframe
from app.technical_analysis import indicators as ind
from app.technical_analysis import structure as st
from app.technical_analysis.engine import analyze_series
from app.technical_analysis.mtf import compare_timeframes
from app.technical_analysis.series import build_series
from tests.ta_helpers import candles_from_closes, flat_closes, now_after, trend_closes

TF = Timeframe.H1


def arrays(n=400):
    cs = candles_from_closes(trend_closes(n, 0.5, wave=12, period=17), TF,
                             volumes=[100 + (i * 37) % 91 for i in range(n)])
    return ([float(c.high) for c in cs], [float(c.low) for c in cs], [float(c.close) for c in cs],
            [float(c.volume) for c in cs], [c.open_time for c in cs])


# ------------------------------------------------------------------- look-ahead bias

@pytest.mark.parametrize("name", ["ema", "rsi", "macd", "atr", "adx", "bollinger", "rvol", "obv", "vwap", "vsma"])
def test_no_look_ahead_value_at_k_only_depends_on_data_up_to_k(name):
    h, lo, c, v, t = arrays()
    f = {
        "ema": lambda k: ind.ema(c[:k], 200), "rsi": lambda k: ind.rsi(c[:k], 14),
        "macd": lambda k: ind.macd(c[:k])["histogram"], "atr": lambda k: ind.atr(h[:k], lo[:k], c[:k], 14),
        "adx": lambda k: ind.adx(h[:k], lo[:k], c[:k], 14)["adx"], "bollinger": lambda k: ind.bollinger(c[:k], 20)["percent_b"],
        "rvol": lambda k: ind.relative_volume(v[:k], 20), "obv": lambda k: ind.obv(c[:k], v[:k]),
        "vwap": lambda k: ind.session_vwap(t[:k], h[:k], lo[:k], c[:k], v[:k]), "vsma": lambda k: ind.sma(v[:k], 20),
    }[name]
    full = f(len(c))
    for k in range(1, len(c) + 1, 3):
        a, b = f(k)[-1], full[k - 1]
        assert (a is None) == (b is None), k
        if a is not None:
            assert a == pytest.approx(b, rel=1e-12, abs=1e-12), k


def test_confirmed_pivots_never_repaint():
    h, lo, _, _, t = arrays()
    final = {(p.index, p.kind) for p in st.find_pivots(h, lo, t)}
    for k in range(10, len(h) + 1, 4):
        assert {(p.index, p.kind) for p in st.find_pivots(h[:k], lo[:k], t[:k])} <= final
        assert all(p.index <= k - 1 - st.PIVOT_LOOKBACK for p in st.find_pivots(h[:k], lo[:k], t[:k]))


def test_range_events_use_only_prior_bars():
    closes = flat_closes(60) + [1010.0]
    cs = candles_from_closes(closes)
    h, lo, c = [float(x.high) for x in cs], [float(x.low) for x in cs], [float(x.close) for x in cs]
    ev = st.breakout_events(h, lo, c, [x.open_time for x in cs], [None] * len(c))
    assert ev[-1]["range_level"] == max(h[-21:-1])  # the event bar itself is not part of its range


# --------------------------------------------------------------------------- gaps

def _gapped(shift_hours=48, jump=300.0):
    cs = candles_from_closes(flat_closes(300), TF)
    after = [replace(c, open_time=c.open_time + timedelta(hours=shift_hours),
                     close_time=c.close_time + timedelta(hours=shift_hours),
                     open=c.open + int(jump), high=c.high + int(jump), low=c.low + int(jump), close=c.close + int(jump))
             for c in cs[250:]]
    return cs[:250] + after, after


def test_gap_no_longer_distorts_indicators():
    """Regression: a 48 h gap with a price jump inflated ADX to ~59 on a flat market, status OK."""
    gapped, after = _gapped()
    distorted = analyze_series(build_series(gapped, TF, contiguous_only=False), now_after(gapped))
    assert distorted["indicators"]["adx_14"]["value"] > 40  # the old behaviour, kept only on explicit request
    fixed = analyze_series(build_series(gapped, TF), now_after(gapped))
    clean = analyze_series(build_series(after, TF), now_after(after))
    assert fixed["candle_count"] == 50 and fixed["data_quality"]["excluded_before_last_gap"] == 250
    for name in ("ema_50", "rsi_14", "atr_14", "adx_14", "bollinger_20_2"):
        assert fixed["indicators"][name]["value"] == pytest.approx(clean["indicators"][name]["value"])
    assert fixed["indicators"]["adx_14"]["value"] < 25
    assert "MISSING_CANDLES" in {w["code"] for w in fixed["warnings"]}


def test_short_segment_after_gap_is_insufficient_not_fake():
    cs = candles_from_closes(flat_closes(200), TF)
    gapped = cs[:180] + cs[185:]  # only 15 candles after the gap
    r = analyze_series(build_series(gapped, TF), now_after(gapped))
    assert r["status"] == "INSUFFICIENT_DATA" and r["candle_count"] == 15


# --------------------------------------------------------------------- convergence

def test_seed_weight_and_converged_candle_counts():
    assert ind.seed_weight("ema_200", 199) is None
    assert ind.seed_weight("ema_200", 200) == 1.0
    assert ind.seed_weight("ema_200", 300) == pytest.approx((199 / 201) ** 100)
    assert ind.seed_weight("rsi_14", 78) == pytest.approx((13 / 14) ** 63)
    expected = {"ema_20": 67, "ema_50": 166, "ema_200": 661, "rsi_14": 78, "atr_14": 78, "adx_14": 91, "macd": 86}
    assert {k: ind.converged_candles(k) for k in expected} == expected
    for k, n in expected.items():
        assert ind.seed_weight(k, n) <= 0.01 < ind.seed_weight(k, n - 1)


def test_converged_values_are_window_independent_unstable_ones_are_not():
    c = trend_closes(1500, 0.3, wave=15, period=37)
    ref = ind.ema(c, 200)[-1]
    assert abs(ind.ema(c[-700:], 200)[-1] / ref - 1) < 2e-4  # converged: window start barely matters
    cs = candles_from_closes(c[-250:])
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["indicators"]["ema_200"]["status"] == "UNSTABLE"
    assert "INDICATOR_NOT_CONVERGED" in {w["code"] for w in r["warnings"]}


def test_volatility_percentile_ignores_seed_dominated_atr_values():
    cs = candles_from_closes(flat_closes(100, wave=1.0))
    r = analyze_series(build_series(cs, TF), now_after(cs))
    assert r["volatility"]["percentile_lookback_bars"] == 100 - (ind.converged_candles("atr_14") - 1)


# ------------------------------------------------------------------ multi-timeframe

def test_stale_timeframes_are_excluded_from_agreement_and_volatility():
    tf = lambda cls, fresh, vol: {"trend": {"classification": cls}, "freshness": {"status": fresh},  # noqa: E731
                                  "volatility": {"realized_volatility_annualized": vol}}
    r = compare_timeframes({"1h": tf("BULLISH_TREND", "FRESH", 0.6), "4h": tf("BULLISH_TREND", "FRESH", 0.5),
                            "1d": tf("BEARISH_TREND", "STALE", 2.0)})
    assert r["agreement"] == "ALIGNED_BULLISH" and r["excluded_reasons"] == {"1d": "STALE_DATA"}
    assert set(r["volatility_comparison"]["annualized_by_timeframe"]) == {"1h", "4h"}


# ------------------------------------------------------------------- UTC / alignment

def test_non_utc_timestamps_are_normalised_and_vwap_resets_at_utc_midnight():
    tz = timezone(timedelta(hours=-5))
    cs = candles_from_closes(flat_closes(40), TF, start=datetime(2026, 1, 1, 20, tzinfo=UTC))
    local = [replace(c, open_time=c.open_time.astimezone(tz), close_time=c.close_time.astimezone(tz)) for c in cs]
    s = build_series(local, TF)
    assert all(t.utcoffset() == timedelta(0) for t in s.open_time)
    ref = build_series(cs, TF)
    assert ind.session_vwap(s.open_time, s.high, s.low, s.close, s.volume) == \
        ind.session_vwap(ref.open_time, ref.high, ref.low, ref.close, ref.volume)


def test_misaligned_candles_are_excluded():
    cs = candles_from_closes(flat_closes(40), TF)
    cs[39] = replace(cs[39], open_time=cs[39].open_time + timedelta(minutes=7))
    s = build_series(cs, TF)
    assert s.misaligned_removed == 1 and len(s) == 39
    assert "MISALIGNED_CANDLES" in {w.code for w in s.warnings}


# --------------------------------------------------------------------- consolidation

def test_consolidation_detected_after_volatility_contraction():
    closes = [1000 + 20 * math.sin(i / 3) for i in range(220)] + flat_closes(40, wave=0.3, period=7)
    cs = candles_from_closes(closes, spread=0.2)
    r = analyze_series(build_series(cs, TF), now_after(cs))
    cons = r["structure"]["consolidation"]
    assert cons["detected"] is True and cons["bandwidth_percentile"] <= 20 and cons["adx"] < 20
    assert "CONSOLIDATION" in r["states"]


def test_no_consolidation_in_a_strong_trend():
    cs = candles_from_closes(trend_closes(300, 3.0))
    assert analyze_series(build_series(cs, TF), now_after(cs))["structure"]["consolidation"]["detected"] is False
