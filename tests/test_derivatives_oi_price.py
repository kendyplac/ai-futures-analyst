"""Stage 7.5-B.1: OI change and price-vs-OI analysis. Pure unit tests; SYNTHETIC data; no network, no DB."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.derivatives.alignment import HORIZONS, AlignmentReport, select_buckets
from app.derivatives.models import TimingError
from app.derivatives.oi_price import (
    ChangeStatus as S,
)
from app.derivatives.oi_price import (
    Combination,
    Direction,
    open_interest_changes,
    price_oi_analysis,
)
from app.derivatives.units import rounded
from app.market_data.okx import OkxSwapAdapter
from app.market_data.timeframes import Timeframe

H = timedelta(hours=1)
MS = timedelta(milliseconds=1)
T0 = datetime(2026, 11, 1, tzinfo=UTC)
AS_OF = T0 + timedelta(hours=48)  # the latest 1H bucket ends exactly here
OKX = OkxSwapAdapter.OI_HISTORY_PERIODS


@dataclass
class Bucket:
    period_start: datetime
    period_end: datetime
    available_at: datetime
    is_final: bool = True
    oi_contracts: Decimal | None = None
    oi_coin: Decimal | None = None
    oi_coin_ccy: str | None = "BTC"
    oi_usd: Decimal | None = None
    oi_usd_ccy: str | None = "USDT"


@dataclass
class Candle:
    open_time: datetime
    close_time: datetime
    close: Decimal | str | float
    is_final: bool = True


def D(x):
    return Decimal(str(x))


def pct(old, new):
    """The documented percent: (new - old) / |old| x 100, 50 significant digits."""
    return rounded(lambda: (D(new) - D(old)) * 100 / abs(D(old)))


def bucket(end, coin="100", *, tf=H, final=True, avail=None, **kw):
    kw.setdefault("oi_coin", None if coin is None else D(coin))
    return Bucket(end - tf, end, end if avail is None else avail, final, **kw)


def candle(end, close="100", *, tf=Timeframe.H1, final=True):
    return Candle(end - tf.delta, end - MS, close if isinstance(close, float) else D(close), final)


def series(values, *, last=AS_OF, tf=H):
    """Buckets ending at last - (n-1)*tf ... last, one value each (oldest first)."""
    n = len(values)
    return [bucket(last - tf * (n - 1 - i), v, tf=tf) for i, v in enumerate(values)]


def candles(values, *, last=AS_OF, tf=Timeframe.H1):
    n = len(values)
    return [candle(last - tf.delta * (n - 1 - i), v, tf=tf) for i, v in enumerate(values)]


def flat(n=25, oi="100", px="100"):
    return series([oi] * n), candles([px] * n)


def age_for(period):
    """A period-appropriate limit: one bar + 1 h (finality grace and collection delay)."""
    return OKX.get(period, 3600) + 3600


def oi(buckets, period="1H", **kw):
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("max_age_seconds", age_for(period))
    return open_interest_changes(buckets, period, **kw)


def po(b, c, period="1H", **kw):
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("max_age_seconds", age_for(period))
    return price_oi_analysis(b, c, period, **kw)


def span(change, hours, *, to=AS_OF):
    """The change really runs from ``to - hours`` to ``to`` (exact timestamps)."""
    assert change.to_time == to and change.from_time == to - hours * H


# ------------------------------------------------------------------ OI changes


def test_every_horizon_uses_its_exact_start_and_end_and_value():
    b = series([1000 + i * i for i in range(25)])  # unique value per bucket: a wrong start shows
    r = oi(b)
    assert list(r) == ["1h", "4h", "24h"] and all(x.status is S.OK and x.reason is None for x in r.values())
    for name, hours, start_value in (("1h", 1, 1529), ("4h", 4, 1400), ("24h", 24, 1000)):
        c = r[name].change
        span(c, hours)
        assert (c.from_value, c.to_value, c.absolute) == (D(start_value), D(1576), D(1576 - start_value))
        assert c.percent == pct(start_value, 1576) and c.direction is Direction.UP
    assert r["24h"].change.percent == D("57.6")
    assert r["1h"].unit == "coin" and r["1h"].currency == "BTC" and r["1h"].rejected == {}


def test_decimal_precision_is_exact_not_float():
    b = series(["0.1"] * 24 + ["0.3"])
    b[-2].oi_coin = D("0.2")
    c = oi(b)["1h"].change
    assert (c.from_value, c.to_value, c.absolute, c.percent) == (D("0.2"), D("0.3"), D("0.1"), D(50))
    assert isinstance(c.absolute, Decimal)
    tiny = oi(series(["0.0000000001"] * 24 + ["0.0000000003"]))["24h"].change
    assert tiny.absolute == D("0.0000000002") and tiny.percent == D(200)


@pytest.mark.parametrize("new,direction", [("120", Direction.UP), ("80", Direction.DOWN), ("100", Direction.FLAT)])
def test_positive_negative_zero_change(new, direction):
    c = oi(series(["100"] * 24 + [new]))["24h"].change
    span(c, 24)
    assert c.direction is direction and c.absolute == D(new) - 100 and c.percent == pct(100, new)


def test_zero_start_has_no_percent_but_keeps_absolute_and_direction():
    c = oi(series(["0"] + ["5"] * 24))["24h"].change
    span(c, 24)
    assert c.percent is None and c.absolute == D(5) and c.direction is Direction.UP and c.from_value == 0


def test_units_are_never_mixed():
    b = series(["100"] * 25)
    for x in b:
        x.oi_contracts, x.oi_usd = D(7), D(1000)
    b[-1].oi_contracts, b[-1].oi_usd = D(9), D(900)
    c = oi(b, unit="contracts")["24h"]
    assert (c.change.absolute, c.currency, c.unit) == (D(2), None, "contracts")
    u = oi(b, unit="usd")["24h"]
    assert (u.change.absolute, u.currency) == (D(-100), "USDT") and u.change.direction is Direction.DOWN
    assert oi(b)["24h"].change.absolute == D(0)  # coin untouched by the other units


@pytest.mark.parametrize("which", ["latest", "start"])
def test_missing_value_is_its_own_status_not_missing_history(which):
    b = series(["100"] * 25)
    (b[-1] if which == "latest" else b[0]).oi_coin = None
    r = oi(b)["24h"]
    assert r.status is S.MISSING_VALUE and r.change is None
    assert f"the {which} bucket" in r.reason and "missing value, not missing history" in r.reason
    assert oi(b)["1h"].status is (S.MISSING_VALUE if which == "latest" else S.OK)


def test_unit_absent_everywhere_is_missing_value_not_zero():
    r = oi(series(["100"] * 25), unit="contracts")
    assert all(x.status is S.MISSING_VALUE and x.change is None for x in r.values())


def test_currency_mismatch_between_start_and_latest_is_invalid():
    b = series(["100"] * 25)
    b[-1].oi_coin_ccy = "ETH"
    r = oi(b)
    assert r["24h"].status is S.INVALID and "BTC" in r["24h"].reason and "ETH" in r["24h"].reason
    assert r["1h"].status is S.INVALID
    b = series(["100"] * 25)
    for x in b:
        x.oi_usd = D(5)
    b[-1].oi_usd_ccy = "USDC"
    assert oi(b, unit="usd")["24h"].status is S.INVALID
    b[-1].oi_coin_ccy = None  # a missing currency
    b[-1].oi_usd_ccy = "USDT"
    assert oi(b)["1h"].status is S.INVALID


@pytest.mark.parametrize("bad", ["-1", "NaN", "Infinity"])
def test_negative_or_non_finite_oi_is_invalid(bad):
    r = oi(series(["100"] * 24 + [bad]))
    assert all(x.status is S.INVALID and x.change is None for x in r.values())


def test_extreme_decimals_are_invalid_not_exceptions_for_oi():
    inexact = oi(series(["1"] * 24 + ["1E+2000"]))  # the difference needs > 1000 digits
    assert all(x.status is S.INVALID and "cannot be computed" in x.reason for x in inexact.values())
    overflow = oi(series(["1E+999998"] * 24 + ["2E+999998"]))  # percent beyond the Decimal exponent range
    assert all(x.status is S.INVALID and "Overflow" in x.reason for x in overflow.values())
    ok = oi(series(["1E+30"] * 24 + ["3E+30"]))["24h"].change  # large but valid stays exact
    assert ok.absolute == D("2E+30") and ok.percent == D(200)


def test_no_data_and_bad_arguments():
    assert all(x.status is S.NO_DATA and x.change is None for x in oi([]).values())
    with pytest.raises(ValueError, match="unit"):
        oi([], unit="lots")
    for bad in (-1, float("nan"), float("inf"), True, "7200", None):
        with pytest.raises(ValueError, match="max_age_seconds"):
            open_interest_changes([], "1H", as_of=AS_OF, max_age_seconds=bad)
    for bad in ({}, {"x": 0}, {"x": -3600}, {"x": 1.5}, {"x": True}):
        with pytest.raises(ValueError, match="horizons"):
            oi([], horizons=bad)


def test_stale_latest_bucket_gives_no_numbers():
    r = oi(series(["100"] * 25, last=AS_OF - 3 * H))  # newest ends 3h before as_of, limit 2h
    assert all(x.status is S.STALE and x.change is None and "10800s old (limit 7200s)" in x.reason
               for x in r.values())


def test_freshness_boundary_is_inclusive():
    assert oi(series(["100"] * 25, last=AS_OF - 2 * H))["1h"].status is S.OK  # age == limit
    just_over = oi(series(["100"] * 25, last=AS_OF - 2 * H), as_of=AS_OF + timedelta(seconds=1))
    assert just_over["1h"].status is S.STALE


def test_insufficient_history_per_horizon():
    r = oi(series([str(i) for i in range(5)]))  # 5 hourly buckets: 1h and 4h exist, 24h does not
    assert (r["1h"].status, r["4h"].status, r["24h"].status) == (S.OK, S.OK, S.INSUFFICIENT_HISTORY)
    span(r["4h"].change, 4)
    assert (r["4h"].change.from_value, r["4h"].change.to_value) == (D(0), D(4))
    expected_start = (AS_OF - 24 * H).isoformat()
    assert expected_start in r["24h"].reason and "interpolated" in r["24h"].reason


def test_gap_at_the_start_is_not_bridged_by_a_nearby_bucket():
    b = [x for x in series(["100"] * 25) if x.period_end != AS_OF - 24 * H]  # the exact start is missing
    b.append(bucket(AS_OF - 25 * H, "50"))  # a neighbour one hour earlier must NOT be used
    r = oi(b)
    assert r["24h"].status is S.INSUFFICIENT_HISTORY and r["24h"].change is None
    assert r["1h"].status is S.OK and r["4h"].status is S.OK


def test_one_gap_in_the_middle_does_not_affect_other_horizons():
    b = series([1000 + i * i for i in range(25)])
    b = [x for x in b if x.period_end != AS_OF - 10 * H]
    r = oi(b)
    for name, hours, start_value in (("1h", 1, 1529), ("4h", 4, 1400), ("24h", 24, 1000)):
        span(r[name].change, hours)
        assert r[name].change.from_value == D(start_value)


# --- OI-only periods: no candle alignment needed

LAST_1D = datetime(2026, 11, 3, 16, tzinfo=UTC)  # an OKX 1D (UTC+8) bucket ends at 16:00 UTC


def test_okx_1d_utc8_works_for_oi_only_and_is_not_unaligned():
    b = series(["100", "150", "180"], last=LAST_1D, tf=24 * H)
    r = oi(b, "1D", as_of=LAST_1D + H)
    c = r["24h"].change
    assert r["24h"].status is S.OK and (c.from_time, c.to_time) == (LAST_1D - 24 * H, LAST_1D)
    assert (c.from_value, c.to_value, c.absolute, c.percent) == (D(150), D(180), D(30), D(20))
    assert r["1h"].status is r["4h"].status is S.UNSUPPORTED and "whole number" in r["1h"].reason
    assert S.UNALIGNED not in {x.status for x in r.values()}


@pytest.mark.parametrize("period,seconds", sorted(OKX.items()))
def test_every_okx_oi_period_for_oi_only(period, seconds):
    n = max(86400 // seconds + 2, 3)
    b = series([str(i) for i in range(n)], tf=timedelta(seconds=seconds))
    r = oi(b, period)
    for name, horizon in HORIZONS.items():
        if horizon % seconds:
            assert r[name].status is S.UNSUPPORTED and r[name].change is None
        else:
            steps = horizon // seconds
            assert r[name].status is S.OK
            span(r[name].change, horizon // 3600)
            assert (r[name].change.from_value, r[name].change.to_value) == (D(n - 1 - steps), D(n - 1))


@pytest.mark.parametrize("period", ["snapshot", "1h", "1d", "1dutc", " 1H", "bogus", ""])
def test_only_okx_oi_periods_are_supported_and_matching_is_exact(period):
    r = oi(series(["100"] * 25), period)
    assert all(x.status is S.UNSUPPORTED and x.change is None and "not an OKX open-interest period" in x.reason
               for x in r.values())


def test_horizon_must_be_whole_number_of_bars_and_history_is_checked_separately():
    r = oi(series(["100", "110", "120", "130"], tf=4 * H), "4H")  # 12 h of history
    assert r["1h"].status is S.UNSUPPORTED and "whole number" in r["1h"].reason
    assert r["4h"].status is S.OK and r["24h"].status is S.INSUFFICIENT_HISTORY
    c = r["4h"].change
    span(c, 4)
    assert (c.from_value, c.to_value, c.absolute, c.percent) == (D(120), D(130), D(10), pct(120, 130))


def test_wrong_length_bucket_is_never_used_and_is_reported():
    b = series([str(i) for i in range(25)])
    b[-1] = Bucket(AS_OF - 4 * H, AS_OF, AS_OF, True, oi_coin=D(999), oi_coin_ccy="BTC")  # 4h bucket in a 1H series
    r = oi(b)
    c = r["1h"].change  # the newest USABLE bucket is the one ending 1h before as_of
    span(c, 1, to=AS_OF - H)
    assert (c.from_value, c.to_value) == (D(22), D(23))
    assert r["1h"].rejected == {"buckets_wrong_length": 1}
    assert r["24h"].status is S.INSUFFICIENT_HISTORY and "buckets_wrong_length=1" in r["24h"].reason
    assert all(x.change is None or x.change.to_value != D(999) for x in r.values())


def test_provisional_latest_bucket_is_rejected_visibly():
    b = series([str(i) for i in range(25)])
    b[-1].is_final = False
    r = oi(b)["1h"]
    span(r.change, 1, to=AS_OF - H)  # an older final bucket stands in, and the result says so
    assert r.status is S.OK and r.change.to_value == D(23) and r.rejected == {"buckets_not_final": 1}
    stale = oi([x for x in b if x.period_end not in (AS_OF - H, AS_OF - 2 * H)])  # nothing fresh remains: the reason says why
    assert stale["1h"].status is S.STALE and "buckets_not_final=1" in stale["1h"].reason
    assert oi([bucket(AS_OF, final=False)])["1h"].status is S.NO_DATA
    assert "buckets_not_final=1" in oi([bucket(AS_OF, final=False)])["1h"].reason


def test_duplicate_latest_bucket_is_invalid_not_resolved_by_order():
    b = series(["100"] * 25)
    b.append(bucket(AS_OF, "999"))
    r1, r2 = oi(b), oi(list(reversed(b)))
    assert all(x.status is S.INVALID and x.change is None for x in r1.values()) and r1 == r2
    assert r1["1h"].rejected == {"buckets_duplicate": 2}


def test_identical_duplicate_bucket_is_also_ambiguous():
    b = series(["100"] * 25)
    b.append(bucket(AS_OF, "100"))
    assert all(x.status is S.INVALID for x in oi(b).values())


def test_duplicate_start_bucket_only_hurts_that_horizon():
    b = series([1000 + i * i for i in range(25)])
    b.append(bucket(AS_OF - 4 * H, "7"))
    r = oi(b)
    assert r["4h"].status is S.INVALID and "start period" in r["4h"].reason
    span(r["1h"].change, 1)
    span(r["24h"].change, 24)


# ------------------------------------------------------------------ as_of / look-ahead


def test_buckets_after_as_of_are_never_used():
    b = series([str(i) for i in range(25)])
    b += [bucket(AS_OF + H, "1000"), bucket(AS_OF + 5 * H, "5000")]  # end after as_of
    r = oi(b)
    span(r["1h"].change, 1)
    assert r["1h"].change.to_value == D(24) and r["1h"].rejected == {"buckets_not_available": 2}


def test_bucket_ending_at_as_of_is_included_but_not_yet_available_is_excluded():
    b = series(["100"] * 24 + ["200"])
    assert oi(b)["1h"].change.to_value == D(200)  # end == as_of: included
    b[-1].available_at = AS_OF + MS  # published a millisecond after as_of
    r = oi(b)["1h"]
    span(r.change, 1, to=AS_OF - H)
    assert r.change.to_value == D(100) and r.change.absolute == 0 and r.rejected == {"buckets_not_available": 1}


def test_corrupt_bucket_available_before_its_end_but_ending_after_as_of_is_excluded():
    b = series([str(i) for i in range(25)])
    b.append(Bucket(AS_OF, AS_OF + H, AS_OF - H, True, oi_coin=D(777), oi_coin_ccy="BTC"))  # available_at < period_end
    r = oi(b)
    span(r["1h"].change, 1)
    assert r["1h"].change.to_value == D(24) and r["1h"].rejected == {"buckets_not_available": 1}
    assert all(x.change.to_value != D(777) for x in r.values())


def test_moving_as_of_back_removes_later_data():
    b = series([str(i) for i in range(25)])
    earlier = oi(b, as_of=AS_OF - 3 * H)
    span(earlier["1h"].change, 1, to=AS_OF - 3 * H)
    assert (earlier["1h"].change.from_value, earlier["1h"].change.to_value) == (D(20), D(21))
    assert earlier["24h"].status is S.INSUFFICIENT_HISTORY  # only 22 buckets are known then


def test_aware_non_utc_as_of_is_equivalent_and_naive_is_rejected():
    b = series([str(i) for i in range(25)])
    assert oi(b, as_of=AS_OF.astimezone(timezone(timedelta(hours=8)))) == oi(b)
    with pytest.raises(TimingError):
        oi(b, as_of=datetime(2026, 11, 3))  # noqa: DTZ001 - naive on purpose
    with pytest.raises(TimingError):
        oi(b, "1D", as_of=datetime(2026, 11, 3))  # noqa: DTZ001 - rejected for every period alike
    with pytest.raises(TimingError):
        oi(b, "bogus", as_of=datetime(2026, 11, 3))  # noqa: DTZ001


def test_results_do_not_depend_on_input_order():
    b = series([1000 + i * i for i in range(25)])
    assert oi(b) == oi(list(reversed(b)))


# ------------------------------------------------------------------ freshness is per period (max_age_seconds)


def test_healthy_4h_series_at_mid_bar_age_is_fresh_with_a_period_appropriate_limit():
    last = AS_OF - 2 * H  # the next 4H bar is half over: normal
    b = series([str(i) for i in range(8)], last=last, tf=4 * H)
    for limit in (4 * 3600, 4 * 3600 + 600):  # one bar; bar + grace/tolerance
        r = oi(b, "4H", max_age_seconds=limit)["4h"]
        span(r.change, 4, to=last)
        assert r.status is S.OK and (r.change.from_value, r.change.to_value) == (D(6), D(7))
    c = candles([str(100 + i) for i in range(8)], last=last, tf=Timeframe.H4)
    assert po(b, c, "4H", max_age_seconds=4 * 3600 + 600)["4h"].status is S.OK


def test_4h_series_beyond_its_limit_is_stale():
    b = series([str(i) for i in range(8)], last=AS_OF - 5 * H, tf=4 * H)  # 5 h old
    r = oi(b, "4H", max_age_seconds=4 * 3600 + 600)
    assert r["4h"].status is S.STALE and r["4h"].change is None and "18000s old" in r["4h"].reason


@pytest.mark.parametrize("period,seconds", [("1H", 3600), ("4H", 14400), ("1D", 86400)])
def test_the_900s_snapshot_limit_is_refused_for_bar_series_not_silently_applied(period, seconds):
    b = series(["100"] * 3, tf=timedelta(seconds=seconds))
    with pytest.raises(ValueError, match="below one bar"):
        oi(b, period, max_age_seconds=900)
    with pytest.raises(ValueError, match="below one bar"):
        po(b, [], period if period != "1D" else "1Dutc", max_age_seconds=900)
    oi(b, period, max_age_seconds=seconds)  # exactly one bar is allowed


def test_the_bar_limit_applies_only_where_there_is_a_bar():
    assert oi([], "snapshot", max_age_seconds=1)["1h"].status is S.UNSUPPORTED
    assert po([], [], "1D", max_age_seconds=1)["1h"].status is S.UNALIGNED


# ------------------------------------------------------------------ malformed rows


def test_missing_attributes_raise_a_clear_value_error():
    class Bare:
        pass

    class NoOI:  # a bucket without the OI columns
        period_start = period_end = available_at = AS_OF
        is_final = True

    with pytest.raises(ValueError, match="bucket row Bare lacks required attribute"):
        oi([Bare()])
    with pytest.raises(ValueError, match=r"lacks required attribute\(s\) \['oi_coin', 'oi_coin_ccy'\]"):
        oi([NoOI()])
    with pytest.raises(ValueError, match=r"\['oi_contracts'\]"):
        oi([NoOI()], unit="contracts")
    with pytest.raises(ValueError, match="lacks required attribute"):
        oi([NoOI()], "bogus")  # malformed rows fail closed even when the period is refused
    b, c = flat()
    with pytest.raises(ValueError, match=r"candle row Bare lacks required attribute\(s\) \['close'\]"):
        po(b, [Bare()])
    with pytest.raises(ValueError, match="lacks required attribute"):
        po([Bare()], c)

    class NoClose:
        open_time, close_time, is_final = AS_OF - H, AS_OF - MS, True

    with pytest.raises(ValueError, match=r"\['close'\]"):
        po(b, [NoClose()])


# ------------------------------------------------------------------ price + OI


def _two(price_new, oi_new, *, price_old="100", oi_old="100", n=25):
    return po(series([oi_old] * (n - 1) + [oi_new]), candles([price_old] * (n - 1) + [price_new]))


@pytest.mark.parametrize("price_new,oi_new,combo", [
    ("110", "120", Combination.PRICE_UP_OI_UP),
    ("110", "80", Combination.PRICE_UP_OI_DOWN),
    ("90", "120", Combination.PRICE_DOWN_OI_UP),
    ("90", "80", Combination.PRICE_DOWN_OI_DOWN)])
def test_four_combinations_on_every_horizon(price_new, oi_new, combo):
    r = _two(price_new, oi_new)
    for name, hours in (("1h", 1), ("4h", 4), ("24h", 24)):
        x = r[name]
        assert x.status is S.OK and x.combination is combo and x.note is None and x.reason is None
        span(x.price, hours)
        span(x.oi.change, hours)  # price and OI run over the identical two instants
        assert (x.price.from_value, x.price.to_value) == (D(100), D(price_new))
        assert (x.oi.change.from_value, x.oi.change.to_value) == (D(100), D(oi_new))
        assert x.price.absolute == D(price_new) - 100 and x.oi.change.absolute == D(oi_new) - 100


def test_price_and_oi_percentages():
    r = _two("102.5", "95")["24h"]
    assert r.price.percent == D("2.5") and r.oi.change.percent == D(-5)


def test_each_horizon_pairs_its_own_start_for_price_and_oi():
    b = series([1000 + i * i for i in range(25)])  # OI rises everywhere
    c = candles([400 - (i - 12) ** 2 for i in range(25)])  # price peaks at index 12: 256 at both ends of 24h
    r = po(b, c)
    for name, hours, oi_start, px_start, direction, combo in (
            ("1h", 1, 1529, 279, Direction.DOWN, Combination.PRICE_DOWN_OI_UP),
            ("4h", 4, 1400, 336, Direction.DOWN, Combination.PRICE_DOWN_OI_UP),
            ("24h", 24, 1000, 256, Direction.FLAT, None)):
        x = r[name]
        span(x.price, hours)
        span(x.oi.change, hours)
        assert (x.price.from_value, x.price.to_value, x.price.absolute) == (D(px_start), D(256), D(256 - px_start))
        assert x.price.percent == pct(px_start, 256) and x.price.direction is direction
        assert (x.oi.change.from_value, x.oi.change.to_value) == (D(oi_start), D(1576))
        assert x.combination is combo and (x.note is None) is (combo is not None)


@pytest.mark.parametrize("price_new,oi_new", [("100", "120"), ("110", "100"), ("100", "100")])
def test_flat_side_gives_no_combination_but_ok_data(price_new, oi_new):
    r = _two(price_new, oi_new)["1h"]
    assert r.status is S.OK and r.combination is None and "unchanged" in r.note
    assert Direction.FLAT in (r.price.direction, r.oi.change.direction)


def test_zero_oi_base_still_classifies():
    r = _two("110", "5", oi_old="0")["24h"]
    assert r.combination is Combination.PRICE_UP_OI_UP and r.oi.change.percent is None and r.price.percent == D(10)


def test_price_oi_no_data_stale_and_insufficient():
    _, c = flat()
    assert all(x.status is S.NO_DATA and x.price is None for x in po([], c).values())
    stale = po(series(["1"] * 25, last=AS_OF - 3 * H), candles(["1"] * 25, last=AS_OF - 3 * H))
    assert all(x.status is S.STALE and x.price is None and x.oi is None for x in stale.values())
    short = po(series(["1", "2", "3", "4", "5"]), candles(["1", "2", "3", "4", "5"]))
    assert (short["1h"].status, short["4h"].status, short["24h"].status) == (S.OK, S.OK, S.INSUFFICIENT_HISTORY)
    span(short["4h"].price, 4)
    assert (short["4h"].price.from_value, short["4h"].price.to_value) == (D(1), D(5))


def test_missing_oi_value_in_price_analysis_is_a_missing_value():
    b, c = flat()
    r = po(b, c, unit="contracts")
    assert all(x.status is S.MISSING_VALUE and x.price is None and "missing value" in x.reason for x in r.values())


def test_missing_candle_at_latest_or_start_is_insufficient_not_filled():
    b, c = flat()
    no_latest = po(b, [x for x in c if x.close_time != AS_OF - MS])
    assert all(x.status is S.INSUFFICIENT_HISTORY and f"no final candle ends at {AS_OF.isoformat()}" in x.reason
               for x in no_latest.values())
    no_start = po(b, [x for x in c if x.close_time != AS_OF - 4 * H - MS])
    assert no_start["4h"].status is S.INSUFFICIENT_HISTORY
    assert (AS_OF - 4 * H).isoformat() in no_start["4h"].reason
    span(no_start["1h"].price, 1)
    span(no_start["24h"].price, 24)


def test_candle_after_as_of_or_not_final_is_not_used():
    b, c = flat()
    c[-1].is_final = False
    r = po(b, c)
    assert all(x.status is S.INSUFFICIENT_HISTORY for x in r.values()) and r["1h"].rejected == {"candles_not_final": 1}
    b, c = flat()
    c.append(candle(AS_OF + H, "999"))  # in the future of as_of
    x = po(b, c)["1h"]
    span(x.price, 1)
    assert x.price.to_value == D(100) and x.rejected == {"candles_after_as_of": 1}


def test_conflicting_candles_are_invalid_and_identical_ones_merge():
    b, c = flat()
    r = po(b, c + [candle(AS_OF, "101")])
    assert all(x.status is S.INVALID and "conflicting" in x.reason for x in r.values())
    assert r["1h"].rejected == {"candles_conflicting": 2, "buckets_ambiguous_candle": 1}
    assert po(b, c + [candle(AS_OF, "100")])["1h"].status is S.OK


@pytest.mark.parametrize("bad", ["0", "-5", "NaN", 100.5])
def test_non_positive_non_finite_or_float_prices_are_invalid(bad):
    b, c = flat()
    c[-1].close = bad if isinstance(bad, float) else D(bad)
    r = po(b, c)
    assert r["1h"].status is S.INVALID and r["1h"].price is None and r["1h"].oi is None


def test_extreme_prices_are_invalid_not_exceptions():
    b, c = flat()
    c[-1].close = D("1E+2000")  # the difference is not exactly representable
    r = po(b, c)
    assert all(x.status is S.INVALID and "price change cannot be computed" in x.reason for x in r.values())
    b = series(["100"] * 25)
    c = candles(["1E+999998"] * 24 + ["2E+999998"])  # percent beyond the Decimal exponent range
    r = po(b, c)
    assert all(x.status is S.INVALID and "Overflow" in x.reason for x in r.values())
    c = candles(["1E+30"] * 24 + ["3E+30"])  # large but valid: exact
    ok = po(b, c)["24h"].price
    assert ok.absolute == D("2E+30") and ok.percent == D(200)


def test_price_path_keeps_strict_candle_alignment():
    b, c = flat()
    one_d = po(b, c, "1D")
    assert all(x.status is S.UNALIGNED and "UTC+8" in x.reason for x in one_d.values())
    assert all(x.status is S.UNSUPPORTED for x in po(b, c, "snapshot").values())
    assert all(x.status is S.UNSUPPORTED for x in po(b, c, "5m").values())  # a real OKX period, no verified candle map
    # 1H buckets against 4h candles that end at the same instants are never paired
    assert all(x.status is S.INSUFFICIENT_HISTORY for x in po(b, candles(["100"] * 8, tf=Timeframe.H4)).values())
    ok = po(series(["100", "110"], tf=4 * H), candles(["100", "110"], tf=Timeframe.H4), "4H")
    assert ok["4h"].combination is Combination.PRICE_UP_OI_UP and ok["1h"].status is S.UNSUPPORTED
    span(ok["4h"].price, 4)
    # OI-only on the same 1D data is NOT refused (see test_okx_1d_utc8_works_for_oi_only_and_is_not_unaligned)
    assert oi(series(["1", "2"], last=LAST_1D, tf=24 * H), "1D", as_of=LAST_1D)["24h"].status is S.OK


def test_price_oi_look_ahead_protection():
    b, c = flat()
    b.append(bucket(AS_OF + H, "9999"))
    c.append(candle(AS_OF + H, "9999"))
    r = po(b, c)["1h"]
    span(r.price, 1)
    span(r.oi.change, 1)
    assert r.status is S.OK and r.combination is None
    earlier = po(b, c, as_of=AS_OF - 3 * H)["1h"]  # as_of moved back: later buckets and candles vanish
    span(earlier.price, 1, to=AS_OF - 3 * H)
    span(earlier.oi.change, 1, to=AS_OF - 3 * H)


def test_input_order_does_not_matter_for_price_oi():
    b, c = series([str(100 + i) for i in range(25)]), candles([str(50 + 2 * i) for i in range(25)])
    assert po(b, c) == po(list(reversed(b)), list(reversed(c)))


def test_as_dict_is_plain_and_carries_meaning_and_rejected():
    b, c = series([str(100 + i) for i in range(26)]), candles([str(50 + 2 * i) for i in range(26)])
    b[-1].is_final = False  # the provisional newest bucket is skipped; so is its candle here
    c = c[:-1]
    d = po(b, c)["24h"].as_dict()
    assert d["status"] == "OK" and d["combination"] == "price_up_oi_up" and "not a signal" in d["meaning"]
    assert d["oi"]["change"]["direction"] == "UP" and d["price"]["direction"] == "UP"
    assert d["rejected"] == {"buckets_not_final": 1} and d["oi"]["rejected"] == d["rejected"]
    assert oi(b)["1h"].as_dict()["rejected"] == {"buckets_not_final": 1}


def test_custom_horizons_validated():
    b, c = flat()
    x = po(b, c, horizons={"2h": 7200})["2h"]
    assert x.status is S.OK
    span(x.price, 2)
    for bad in ({}, {"x": 0}, {"x": -3600}, {"x": 1.5}):
        with pytest.raises(ValueError, match="horizons"):
            po(b, c, horizons=bad)


# ------------------------------------------------------------------ shared selection stays in step with align


def test_oi_only_selection_matches_select_buckets_exactly():
    b = series(["100"] * 25)
    b.append(bucket(AS_OF + H))
    report = AlignmentReport()
    kept = select_buckets(b, H, AS_OF, report)
    assert len(kept) == 25 and report.buckets_not_available == 1
    assert oi(b)["1h"].rejected == {"buckets_not_available": report.buckets_not_available}
