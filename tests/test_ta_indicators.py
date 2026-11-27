"""Indicator mathematics on deterministic synthetic data with hand-derived reference values."""

import math
from datetime import UTC, datetime, timedelta

import pytest

from app.technical_analysis import indicators as ind

# Rounded closes from the classic StockCharts RSI example (expected values derived by hand below).
WILDER = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61,
          46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64]


def first_index(series):
    return next(i for i, v in enumerate(series) if v is not None)


# ---------------------------------------------------------------- SMA / EMA

def test_sma_hand_values_and_warmup():
    s = ind.sma([1.0, 2.0, 3.0, 4.0, 5.0], 3)
    assert s == [None, None, 2.0, 3.0, 4.0]


def test_ema_hand_values():
    # seed = mean(1,2,3) = 2; alpha = 2/(3+1) = 0.5 -> 0.5*4 + 0.5*2 = 3 -> 0.5*10 + 0.5*3 = 6.5
    assert ind.ema([1.0, 2.0, 3.0, 4.0, 10.0], 3) == [None, None, 2.0, 3.0, 6.5]


@pytest.mark.parametrize("n", [20, 50, 200])
def test_ema_on_linear_series_lags_exactly_half_the_window(n):
    x = [float(i) for i in range(400)]
    e = ind.ema(x, n)
    assert first_index(e) == n - 1  # warm-up
    for i in range(n - 1, 400, 37):
        assert e[i] == pytest.approx(x[i] - (n - 1) / 2, abs=1e-9)


def test_ema_constant_series_is_constant():
    assert set(ind.ema([5.0] * 30, 10)[9:]) == {5.0}


# ---------------------------------------------------------------------- RSI

def test_rsi_matches_hand_computed_wilder_values():
    r = ind.rsi(WILDER, 14)
    assert first_index(r) == 14
    gains, losses = 3.34, 1.40  # sums of the first 14 up / down moves
    ag, al = gains / 14, losses / 14
    assert r[14] == pytest.approx(100 - 100 / (1 + ag / al), abs=1e-9)  # 70.4641...
    ag, al = (ag * 13 + 0.0) / 14, (al * 13 + 0.28) / 14  # next change: 46.28 -> 46.00
    assert r[15] == pytest.approx(100 - 100 / (1 + ag / al), abs=1e-9)
    assert r[14] == pytest.approx(70.464, abs=1e-3)


def test_rsi_extremes_and_flat_series():
    assert ind.rsi([float(i) for i in range(30)], 14)[-1] == 100.0
    assert ind.rsi([float(30 - i) for i in range(30)], 14)[-1] == pytest.approx(0.0)
    assert ind.rsi([10.0] * 30, 14)[-1] is None  # undefined, not a fake 50


def test_rsi_insufficient_data():
    assert ind.rsi([1.0] * 14, 14) == [None] * 14


# --------------------------------------------------------------------- MACD

def test_macd_on_linear_series_is_exactly_seven():
    x = [float(i) for i in range(80)]
    m = ind.macd(x)
    assert first_index(m["macd"]) == 25 and first_index(m["signal"]) == 33
    assert m["macd"][60] == pytest.approx(7.0) and m["signal"][60] == pytest.approx(7.0)
    assert m["histogram"][60] == pytest.approx(0.0, abs=1e-9)  # (26-1)/2 - (12-1)/2 = 7


def test_macd_constant_series_is_zero_and_rejects_bad_periods():
    m = ind.macd([50.0] * 60)
    assert m["macd"][-1] == 0 and m["histogram"][-1] == 0
    with pytest.raises(ValueError):
        ind.macd([1.0] * 60, fast=26, slow=12)


# ---------------------------------------------------------------- ATR / ADX

def test_true_range_and_atr_hand_values():
    h = [10.0, 11.0, 12.0, 11.0, 13.0]
    lo = [9.0, 9.0, 10.0, 9.0, 11.0]
    c = [9.5, 10.5, 11.0, 10.0, 12.0]
    assert ind.true_range(h, lo, c) == [None, 2.0, 2.0, 2.0, 3.0]  # last: |13 - 10| = 3
    a = ind.atr(h, lo, c, 3)
    assert a[:3] == [None, None, None] and a[3] == 2.0
    assert a[4] == pytest.approx((2.0 * 2 + 3.0) / 3)


def _channel(n, step):
    c = [100.0 + step * i for i in range(n)]
    return [x + 1 for x in c], [x - 1 for x in c], c


def test_adx_perfect_uptrend_and_downtrend():
    up = ind.adx(*_channel(60, 1.0), 14)
    assert first_index(up["adx"]) == 27 and first_index(up["plus_di"]) == 14
    assert up["adx"][-1] == pytest.approx(100.0) and up["plus_di"][-1] == pytest.approx(50.0)
    assert up["minus_di"][-1] == 0.0
    down = ind.adx(*_channel(60, -1.0), 14)
    assert down["adx"][-1] == pytest.approx(100.0) and down["minus_di"][-1] == pytest.approx(50.0)


def test_adx_without_directional_movement_is_zero():
    flat = ind.adx([11.0] * 40, [9.0] * 40, [10.0] * 40, 14)
    assert flat["adx"][-1] == 0.0 and flat["plus_di"][-1] == 0.0


def test_atr_constant_range():
    h, lo, c = _channel(30, 0.0)
    assert ind.atr(h, lo, c, 14)[-1] == pytest.approx(2.0)


# --------------------------------------------------------------- Bollinger

def test_bollinger_population_stdev():
    b = ind.bollinger([float(i) for i in range(1, 21)], 20, 2.0)
    sd = math.sqrt((20 ** 2 - 1) / 12)  # population stdev of 1..20
    assert b["middle"][19] == 10.5
    assert b["upper"][19] == pytest.approx(10.5 + 2 * sd) and b["lower"][19] == pytest.approx(10.5 - 2 * sd)
    assert b["bandwidth"][19] == pytest.approx(4 * sd / 10.5)
    assert b["percent_b"][19] == pytest.approx((20 - (10.5 - 2 * sd)) / (4 * sd))
    assert first_index(b["middle"]) == 19


def test_bollinger_flat_series_has_zero_width_and_undefined_percent_b():
    b = ind.bollinger([7.0] * 25, 20)
    assert b["upper"][-1] == b["lower"][-1] == 7.0 and b["bandwidth"][-1] == 0 and b["percent_b"][-1] is None


# ------------------------------------------------------------------ volume

def test_volume_sma_relative_volume_and_zero_baseline():
    v = [1.0] * 20 + [3.0]
    assert ind.sma(v, 20)[19] == 1.0
    rv = ind.relative_volume(v, 20)
    assert first_index(rv) == 20 and rv[20] == 3.0  # current bar excluded from its own baseline
    assert ind.relative_volume([0.0] * 21, 20)[20] is None  # no fake ratio


def test_obv_hand_values():
    assert ind.obv([10.0, 11.0, 11.0, 10.0, 12.0], [5.0, 6.0, 7.0, 8.0, 9.0]) == [0, 6, 6, -2, 7]


def test_session_vwap_resets_at_utc_midnight():
    d1 = datetime(2026, 1, 1, 22, tzinfo=UTC)
    times = [d1, d1 + timedelta(hours=1), d1 + timedelta(hours=2)]  # third bar is the next UTC day
    vw = ind.session_vwap(times, [12.0, 13.0, 20.0], [8.0, 9.0, 18.0], [10.0, 11.0, 19.0], [1.0, 3.0, 2.0])
    assert vw[0] == 10.0 and vw[1] == pytest.approx((10 * 1 + 11 * 3) / 4) and vw[2] == 19.0
    assert ind.session_vwap(times[:1], [12.0], [8.0], [10.0], [0.0]) == [None]  # zero volume


def test_log_return_std():
    assert ind.log_return_std([100.0 * 1.01 ** i for i in range(30)], 20)[-1] == pytest.approx(0.0, abs=1e-12)
    with pytest.raises(ValueError):
        ind.log_return_std([1.0, 0.0, 1.0], 2)


# ------------------------------------------------------------ input checks

@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), None])
def test_non_finite_input_is_rejected_not_zero_filled(bad):
    values = [1.0] * 30
    values[10] = bad
    for fn in (lambda v: ind.sma(v, 5), lambda v: ind.rsi(v, 14), lambda v: ind.ema(v, 5),
               lambda v: ind.bollinger(v, 20), lambda v: ind.relative_volume(v, 20)):
        with pytest.raises(ValueError):
            fn(values)


def test_invalid_period_and_mismatched_lengths():
    with pytest.raises(ValueError):
        ind.sma([1.0, 2.0], 0)
    with pytest.raises(ValueError):
        ind.atr([1.0, 2.0], [1.0], [1.0, 2.0], 1)


def test_warmup_table_matches_implementations():
    x = [100.0 + math.sin(i / 3) + i * 0.1 for i in range(260)]
    h, lo = [v + 1 for v in x], [v - 1 for v in x]
    assert first_index(ind.ema(x, 20)) == ind.WARMUP["ema_20"]
    assert first_index(ind.ema(x, 50)) == ind.WARMUP["ema_50"]
    assert first_index(ind.ema(x, 200)) == ind.WARMUP["ema_200"]
    assert first_index(ind.rsi(x, 14)) == ind.WARMUP["rsi_14"]
    assert first_index(ind.macd(x)["histogram"]) == ind.WARMUP["macd"]
    assert first_index(ind.atr(h, lo, x, 14)) == ind.WARMUP["atr_14"]
    assert first_index(ind.adx(h, lo, x, 14)["adx"]) == ind.WARMUP["adx_14"]
    assert first_index(ind.bollinger(x, 20)["middle"]) == ind.WARMUP["bollinger_20_2"]
    assert first_index(ind.relative_volume(x, 20)) == ind.WARMUP["relative_volume_20"]


def test_percentile_rank():
    assert ind.percentile_rank([1, 2, 3, 4], 5) == 100.0
    assert ind.percentile_rank([1, 2, 3, 4], 0) == 0.0
    assert ind.percentile_rank([1, 2, 3, 4], 2.5) == 50.0
