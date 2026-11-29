"""Stage 7.5-B.2: funding level and change over 1h/4h/24h. Pure unit tests; SYNTHETIC data; no network, no DB."""

import random
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.derivatives.funding_changes import (
    DIFFERENT_SETTLEMENT_CAVEAT,
    PAYMENT_CONVENTION_REFERENCE,
    Basis,
    Sign,
    TargetRelation,
    funding_changes,
)
from app.derivatives.horizon_change import ChangeStatus as S
from app.derivatives.horizon_change import Direction
from app.derivatives.models import TimingError
from app.derivatives.units import exact, rounded

H = timedelta(hours=1)
GRACE = timedelta(minutes=5)  # the collector's default finality grace for settlements
T = datetime(2026, 11, 3, 16, tzinfo=UTC)  # a settlement instant on the 8 h grid
AS_OF = T + timedelta(minutes=10)
NEXT = T + 8 * H  # the settlement the current estimates predict


@dataclass
class Row:
    funding_time: datetime
    event_time: datetime
    available_at: datetime
    realized_rate: object = None
    rate: object = None
    interval_seconds: object = 28800
    is_final: bool = True
    exchange: str = "okx"
    symbol: str = "BTC-USDT-SWAP"
    kind: str = "settled"


def D(x):
    return Decimal(str(x))


def settled(ft, realized, interval=28800, rate="0.0009"):
    """A settlement as the collector stores it: event_time = funding_time, usable from funding_time + grace."""
    return Row(ft, ft, ft + GRACE, None if realized is None else D(realized), D(rate), interval, kind="settled")


def settlements(values, *, every=8, last=T):
    """Settlements every ``every`` hours ending at ``last`` (oldest first), each with that interval."""
    n = len(values)
    return [settled(last - every * H * (n - 1 - i), v, every * 3600) for i, v in enumerate(values)]


def est(observed, rate, funding_time=NEXT, interval=28800):
    return Row(funding_time, observed, observed, None, None if rate is None else D(rate), interval, kind="estimate")


def fc(rows, kind="settled", **kw):
    kw.setdefault("as_of", AS_OF)
    kw.setdefault("max_age_seconds", 1800)
    if kind == "estimate":
        kw.setdefault("tolerance_seconds", 1800)
    return funding_changes(rows, kind, **kw)


# ------------------------------------------------------------------ settled: horizons and exact values


def test_settled_8h_funding_exact_24h_and_no_1h_or_4h():
    rows = settlements(["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"])  # T-32h ... T
    r = fc(rows)
    assert list(r) == ["1h", "4h", "24h"]
    for name in ("1h", "4h"):
        assert r[name].status is S.UNSUPPORTED and r[name].change is None
        assert "whole number of the latest 28800s funding interval" in r[name].reason
    x = r["24h"]
    assert x.status is S.OK and x.reason is None and x.kind == "settled" and x.value_field == "realized_rate"
    c = x.change
    assert (c.from_time, c.to_time, c.from_value, c.to_value) == (T - 24 * H, T, D("0.0004"), D("0.0001"))
    assert c.absolute == D("-0.0003") and x.basis_points == -3 and c.percent == -75 and c.direction is Direction.DOWN
    assert x.basis is Basis.RAW and x.rounded_endpoints == () and x.percent_reason is None
    assert (x.from_rate, x.to_rate) == (D("0.0004"), D("0.0001"))  # realized_rate, never rate (0.0009)
    assert (x.from_interval_seconds, x.to_interval_seconds) == (28800, 28800)
    assert (x.from_sign, x.to_sign) == (Sign.POSITIVE, Sign.POSITIVE)
    assert (x.from_funding_time, x.to_funding_time, x.target_time) == (T - 24 * H, T, T - 24 * H)
    assert (x.elapsed_seconds, x.lag_seconds, x.target_relation, x.caveat) == (86400, 0, None, None)
    lv = x.latest
    assert (lv.time, lv.funding_time, lv.event_time, lv.available_at) == (T, T, T, T + GRACE)
    assert (lv.rate, lv.interval_seconds, lv.rate_8h_equivalent, lv.rate_8h_equivalent_rounded) == (D("0.0001"), 28800,
                                                                                                     D("0.0001"), False)
    assert lv.sign is Sign.POSITIVE and lv.age_seconds == 600 and lv.value_field == "realized_rate"


def test_settled_4h_and_1h_intervals_support_their_horizons():
    r4 = fc(settlements([str(i) for i in range(7)], every=4))  # 0..6, every 4 h
    assert r4["1h"].status is S.UNSUPPORTED and r4["4h"].status is S.OK and r4["24h"].status is S.OK
    assert (r4["4h"].change.from_time, r4["4h"].change.from_value, r4["4h"].change.to_value) == (T - 4 * H, 5, 6)
    assert (r4["24h"].change.from_time, r4["24h"].change.from_value) == (T - 24 * H, 0)
    r1 = fc(settlements([str(i) for i in range(25)], every=1))
    assert all(x.status is S.OK for x in r1.values())
    assert [r1[k].change.from_value for k in ("1h", "4h", "24h")] == [23, 20, 0]


@pytest.mark.parametrize("which", ["start", "latest"])
def test_missing_realized_rate_is_missing_value_with_no_fallback_to_rate(which):
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    rows[0 if which == "start" else -1].realized_rate = None  # its rate (0.0009) must NOT be used instead
    x = fc(rows)["24h"]
    assert x.status is S.MISSING_VALUE and x.change is None and x.latest is None
    assert f"the {which} settled row" in x.reason and "no realized_rate" in x.reason and "no fallback" in x.reason


# ------------------------------------------------------------------ basis: raw vs 8h equivalent


def test_interval_change_compares_8h_equivalents_on_both_ends():
    rows = [settled(T - 24 * H, "0.0004", 28800), settled(T - 16 * H, "0.0003", 28800),
            settled(T - 8 * H, "0.0003", 28800), settled(T - 4 * H, "0.0002", 14400), settled(T, "0.0001", 14400)]
    r = fc(rows)
    x = r["24h"]
    assert x.status is S.OK and x.basis is Basis.EIGHT_HOUR_EQUIVALENT and x.rounded_endpoints == ()
    assert (x.change.from_value, x.change.to_value) == (D("0.0004"), D("0.0002"))  # 0.0001 per 4 h = 0.0002 per 8 h
    assert x.change.absolute == D("-0.0002") and x.basis_points == -2 and x.change.percent == -50
    assert (x.from_rate, x.to_rate, x.from_interval_seconds, x.to_interval_seconds) == (D("0.0004"), D("0.0001"), 28800, 14400)
    assert x.latest.rate_8h_equivalent == D("0.0002")
    same = r["4h"]  # T-4h and T both have a 4 h interval: raw basis
    assert same.basis is Basis.RAW and (same.change.from_value, same.change.to_value) == (D("0.0002"), D("0.0001"))
    assert r["1h"].status is S.UNSUPPORTED
    cov = x.coverage  # intervals inside the window differ: no expected count
    assert cov["interval_seconds"] is None and cov["expected"] is None and cov["missing"] is None and cov["gaps"] is None
    assert cov["present"] == 5 and "interval changes" in cov["reason"]


def test_non_dividing_interval_is_rounded_and_flagged():
    rows = [settled(T - 24 * H, "0.0004", 28800)] + [settled(T - k * 6 * H, "0.0001", 21600) for k in (3, 2, 1, 0)]
    x = fc(rows)["24h"]
    eq_to = rounded(lambda: D("0.0001") * 28800 / 21600)  # x 4/3: not a terminating decimal
    assert x.basis is Basis.EIGHT_HOUR_EQUIVALENT and x.rounded_endpoints == ("to",)
    assert (x.change.from_value, x.change.to_value) == (D("0.0004"), eq_to)
    assert x.change.absolute == exact(lambda: eq_to - D("0.0004"))  # exact difference of the two equivalents
    assert x.latest.rate_8h_equivalent_rounded is True


def test_unknown_interval_gives_missing_value_and_no_number():
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    rows[0].interval_seconds = None  # the oldest stored settlement: interval not derivable
    x = fc(rows)["24h"]
    assert x.status is S.MISSING_VALUE and "interval is unknown at the start point" in x.reason and x.change is None
    unknown_latest = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    unknown_latest[-1].interval_seconds = None
    r = fc(unknown_latest)
    assert r["1h"].status is S.INSUFFICIENT_HISTORY  # horizon rule skipped; no settlement at T-1h
    assert r["24h"].status is S.MISSING_VALUE and "at the latest point" in r["24h"].reason


# ------------------------------------------------------------------ signs, zero and percent (D6)


@pytest.mark.parametrize("old,new,absolute,bp,percent,direction,signs,reason", [
    ("-0.0001", "0", "0.0001", 1, None, Direction.UP, (Sign.NEGATIVE, Sign.ZERO), "same strict sign"),
    ("0", "0.0001", "0.0001", 1, None, Direction.UP, (Sign.ZERO, Sign.POSITIVE), "zero base"),
    ("-0.0001", "0.0001", "0.0002", 2, None, Direction.UP, (Sign.NEGATIVE, Sign.POSITIVE), "same strict sign"),
    ("0.0001", "-0.0001", "-0.0002", -2, None, Direction.DOWN, (Sign.POSITIVE, Sign.NEGATIVE), "same strict sign"),
    ("-0.0002", "-0.0001", "0.0001", 1, D(50), Direction.UP, (Sign.NEGATIVE, Sign.NEGATIVE), None),  # rose, vs |base|
    ("0.0002", "0.0003", "0.0001", 1, D(50), Direction.UP, (Sign.POSITIVE, Sign.POSITIVE), None),
    ("0", "0", "0", 0, None, Direction.FLAT, (Sign.ZERO, Sign.ZERO), "zero base"),
])
def test_sign_transitions_and_when_a_percent_is_allowed(old, new, absolute, bp, percent, direction, signs, reason):
    x = fc(settlements([old, "0.0005", "0.0005", new]))["24h"]
    assert x.status is S.OK and x.change.absolute == D(absolute) and x.basis_points == bp
    assert x.change.percent == percent and x.change.direction is direction and (x.from_sign, x.to_sign) == signs
    assert (x.percent_reason is None) is (reason is None) and (reason is None or reason in x.percent_reason)
    assert x.latest.sign is signs[1]


# ------------------------------------------------------------------ availability, freshness


def test_settlement_inside_its_grace_is_not_yet_usable():
    rows = settlements(["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"])  # T-32h ... T
    x = fc(rows, as_of=T + timedelta(minutes=2))["24h"]  # T is not final before T + 5 min
    assert x.status is S.OK and (x.change.from_time, x.change.to_time) == (T - 32 * H, T - 8 * H)
    assert x.rejected == {"points_not_available": 1} and x.latest.age_seconds == 8 * 3600 + 120


def test_settled_freshness_allows_one_interval_plus_the_limit():
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    assert fc(rows, as_of=T + 8 * H + timedelta(seconds=1800))["24h"].status is S.OK  # age == 28800 + 1800
    stale = fc(rows, as_of=T + 8 * H + timedelta(seconds=1801))["24h"]
    assert stale.status is S.STALE and "30601s old (limit 30600s)" in stale.reason and stale.change is None
    rows[-1].interval_seconds = None  # unknown latest interval: no allowance (strict, as funding_view)
    assert fc(rows, as_of=T + timedelta(seconds=1801))["24h"].status is S.STALE


def test_no_data_and_provisional_or_late_rows_are_counted():
    assert all(x.status is S.NO_DATA and x.change is None for x in fc([]).values())
    rows = settlements(["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"])  # T-32h ... T
    rows[-1].is_final = False
    rows.append(settled(T + 8 * H, "0.0009"))  # in the future of as_of
    rows.append(Row(T + H, T + H, T - H, D("0.0007"), D(0)))  # corrupt: available_at < event_time > as_of
    x = fc(rows, as_of=T + timedelta(minutes=20))["24h"]  # newest usable: T - 8h (T is provisional)
    assert x.status is S.OK and (x.change.from_time, x.change.to_time) == (T - 32 * H, T - 8 * H)
    assert x.rejected == {"points_not_final": 1, "points_not_available": 2}
    assert "points_not_final=1" in fc([rows[-3]])["24h"].reason


def test_duplicates_are_invalid_and_never_resolved_by_order():
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    rows.append(settled(T, "0.0002"))  # conflicting latest
    r1, r2 = fc(rows), fc(list(reversed(rows)))
    assert all(x.status is S.INVALID for x in r1.values()) and r1 == r2 and r1["24h"].rejected == {"points_duplicate": 2}
    start = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    start.append(settled(T - 24 * H, "0.0004"))  # identical duplicate of the 24h start: still ambiguous
    x = fc(start)["24h"]
    assert x.status is S.INVALID and "start" in x.reason


def test_moving_as_of_back_and_look_ahead():
    rows = settlements(["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"])
    x = fc(rows, as_of=T - 8 * H + timedelta(minutes=10))["24h"]
    assert (x.change.from_time, x.change.to_time, x.change.to_value) == (T - 32 * H, T - 8 * H, D("0.0002"))
    assert x.rejected == {"points_not_available": 1}  # T was not available yet


# ------------------------------------------------------------------ identity, kind, malformed rows


@pytest.mark.parametrize("field,value", [("exchange", "binance"), ("symbol", "ETH-USDT-SWAP"), ("kind", "estimate")])
def test_mixed_series_rows_are_rejected(field, value):
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    rows[1] = replace(rows[1], **{field: value})
    with pytest.raises(ValueError, match=f"mixed funding series: {field}"):
        fc(rows)


def test_rows_of_the_other_kind_are_rejected_and_unknown_kinds_unsupported():
    with pytest.raises(ValueError, match="kind=settled, requested estimate"):
        fc(settlements(["0.0001"] * 4), "estimate")
    with pytest.raises(ValueError, match="kind=estimate, requested settled"):
        fc([est(AS_OF, "0.0001")], "settled")
    r = fc([], "predicted")
    assert all(x.status is S.UNSUPPORTED and "unknown funding kind" in x.reason for x in r.values())


def test_tolerance_is_for_estimates_only():
    with pytest.raises(ValueError, match="estimates only"):
        fc(settlements(["0.0001"] * 4), tolerance_seconds=600)


@pytest.mark.parametrize("field,bad", [("realized_rate", D("NaN")), ("realized_rate", D("Infinity")),
                                       ("realized_rate", 0.0001), ("realized_rate", "abc"), ("interval_seconds", 0),
                                       ("interval_seconds", -28800), ("interval_seconds", True),
                                       ("interval_seconds", 28800.0), ("interval_seconds", "8h")])
def test_unusable_values_are_invalid(field, bad):
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    setattr(rows[0], field, bad)  # the 24h start
    x = fc(rows)["24h"]
    assert x.status is S.INVALID and x.change is None


def test_invalid_beats_missing_value():
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    rows[0].realized_rate = None
    rows[-1].realized_rate = D("NaN")
    assert fc(rows)["24h"].status is S.INVALID


def test_extreme_decimals_are_invalid_not_exceptions():
    assert fc(settlements(["0.0001", "0", "0", "1E+2000"]))["24h"].status is S.INVALID
    over = fc(settlements(["1E+999998", "0", "0", "2E+999998"]))["24h"]
    assert over.status is S.INVALID and "cannot be computed" in over.reason


def test_malformed_rows_and_naive_timestamps():
    class Bare:
        pass

    with pytest.raises(ValueError, match="funding row Bare lacks required attribute"):
        fc([Bare()])

    @dataclass
    class NoRealized:
        funding_time: datetime = T
        event_time: datetime = T
        available_at: datetime = T
        interval_seconds: int = 28800
        is_final: bool = True
        exchange: str = "okx"
        symbol: str = "X"
        kind: str = "settled"

    with pytest.raises(ValueError, match=r"\['realized_rate'\]"):
        fc([NoRealized()])
    with pytest.raises(TimingError):
        fc(settlements(["0.0001"] * 4), as_of=datetime(2026, 11, 3, 17))  # noqa: DTZ001 - naive on purpose
    naive = settlements(["0.0001"] * 4)
    naive[0].available_at = datetime(2026, 11, 2, 16)  # noqa: DTZ001 - a naive row timestamp
    with pytest.raises(TimingError):
        fc(naive)
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    assert fc(rows, as_of=AS_OF.astimezone(timezone(timedelta(hours=8)))) == fc(rows)


# ------------------------------------------------------------------ settled coverage


def test_settled_coverage_contiguous_gap_and_duplicate():
    full = fc(settlements(["0.0004", "0.0003", "0.0002", "0.0001"]))["24h"].coverage
    assert (full["interval_seconds"], full["expected"], full["present"], full["ambiguous"], full["missing"]) == (
        28800, 4, 4, 0, 0)
    assert full["missing_times"] == [] and full["fraction"] == 1 and full["gaps"] == [] and full["reason"] is None
    assert (full["window_start"], full["window_end"]) == (T - 24 * H, T)
    gap = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    del gap[1]  # T-16h missing from storage
    g = fc(gap)
    assert g["24h"].status is S.OK  # D5: an interior gap is reported, it does not downgrade
    c = g["24h"].coverage
    assert (c["expected"], c["present"], c["missing"], c["missing_times"]) == (4, 3, 1, [T - 16 * H])
    assert c["fraction"] == D("0.75") and c["gaps"] == [{"from": T - 24 * H, "to": T - 8 * H, "seconds": 57600}]
    dup = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    dup.append(settled(T - 8 * H, "0.0005"))  # ambiguous interior settlement
    d = fc(dup)["24h"]
    assert d.status is S.OK and (d.coverage["present"], d.coverage["ambiguous"], d.coverage["missing"]) == (3, 1, 0)


def test_coverage_is_none_for_non_ok_results():
    assert fc(settlements(["0.0001"] * 2))["24h"].coverage is None


# ------------------------------------------------------------------ estimates: bounded as-of lookback (D2)

L = AS_OF - timedelta(seconds=60)  # the latest estimate


def _estimates():
    return [est(L, "0.0003"), est(L - H - timedelta(seconds=120), "0.0002"),
            est(L - H + timedelta(seconds=60), "0.9"),  # AFTER the 1h target: must never be the start
            est(L - 4 * H - timedelta(seconds=600), "0.0001"),
            est(L - 24 * H, "0.0004", funding_time=T - 16 * H)]  # exactly at the 24h target, another settlement


def test_estimate_targets_lags_and_settlement_relation():
    r = fc(_estimates(), "estimate")
    one = r["1h"]
    assert one.status is S.OK and one.kind == "estimate" and one.value_field == "rate"
    assert (one.target_time, one.change.from_time, one.change.to_time) == (L - H, L - H - timedelta(seconds=120), L)
    assert (one.lag_seconds, one.elapsed_seconds) == (120, 3600 + 120)
    assert (one.change.from_value, one.change.to_value) == (D("0.0002"), D("0.0003"))  # never the 0.9 after target
    assert one.target_relation is TargetRelation.SAME_SETTLEMENT and one.caveat is None
    assert (one.from_funding_time, one.to_funding_time) == (NEXT, NEXT) and one.change.percent == 50
    four = r["4h"]
    assert (four.target_time, four.change.from_time, four.lag_seconds) == (L - 4 * H, L - 4 * H - timedelta(seconds=600), 600)
    day = r["24h"]
    assert day.status is S.OK and (day.target_time, day.change.from_time, day.lag_seconds) == (L - 24 * H, L - 24 * H, 0)
    assert day.target_relation is TargetRelation.DIFFERENT_SETTLEMENT and day.caveat == DIFFERENT_SETTLEMENT_CAVEAT
    assert (day.from_funding_time, day.to_funding_time) == (T - 16 * H, NEXT)
    assert day.change.absolute == D("-0.0001") and day.basis_points == -1 and day.basis is Basis.RAW
    assert day.change.percent is None and "different settlements" in day.percent_reason  # D11
    lv = one.latest
    assert (lv.time, lv.event_time, lv.funding_time, lv.rate, lv.sign) == (L, L, NEXT, D("0.0003"), Sign.POSITIVE)
    assert lv.age_seconds == 60 and lv.rate_8h_equivalent == D("0.0003")


def test_estimate_coverage_reports_observations_and_largest_gap_but_no_expectation():
    c = fc(_estimates(), "estimate")["1h"].coverage
    assert (c["window_start"], c["window_end"], c["observations"], c["ambiguous"]) == (
        L - H - timedelta(seconds=120), L, 3, 0)
    assert c["max_gap_seconds"] == 3600 - 60 and c["expected"] is None and c["missing"] is None and c["fraction"] is None
    assert "no sampling cadence" in c["reason"]


def test_tolerance_boundary_is_exact():
    base = [est(L, "0.0003")]
    at_limit = fc(base + [est(L - H - timedelta(seconds=1800), "0.0002")], "estimate")["1h"]
    assert at_limit.status is S.OK and at_limit.lag_seconds == 1800
    beyond = fc(base + [est(L - H - timedelta(seconds=1801), "0.0002")], "estimate")["1h"]
    assert beyond.status is S.INSUFFICIENT_HISTORY and beyond.change is None
    assert "1801s before the target" in beyond.reason and "beyond the tolerance of 1800s" in beyond.reason
    exact_hit = fc(base + [est(L - H, "0.0002")], "estimate", tolerance_seconds=0)["1h"]
    assert exact_hit.status is S.OK and exact_hit.lag_seconds == 0
    assert fc(base + [est(L - H - timedelta(seconds=1), "0.0002")], "estimate", tolerance_seconds=0)["1h"].status is (
        S.INSUFFICIENT_HISTORY)


def test_only_later_observations_never_serve_as_the_start():
    r = fc([est(L, "0.0003"), est(L - H + timedelta(seconds=1), "0.0002")], "estimate")["1h"]
    assert r.status is S.INSUFFICIENT_HISTORY and "at or before the target" in r.reason


@pytest.mark.parametrize("bad", [None, -1, float("nan"), float("inf"), True, "600"])
def test_tolerance_must_be_explicit_and_valid(bad):
    with pytest.raises(ValueError, match="tolerance_seconds"):
        funding_changes([], "estimate", as_of=AS_OF, max_age_seconds=1800, tolerance_seconds=bad)


def test_tolerance_must_stay_below_the_smallest_horizon():
    with pytest.raises(ValueError, match="below the smallest horizon"):
        fc([], "estimate", tolerance_seconds=3600)
    assert fc([], "estimate", tolerance_seconds=3600, horizons={"2h": 7200})["2h"].status is S.NO_DATA
    with pytest.raises(ValueError, match="below the smallest horizon"):
        fc([], "estimate", tolerance_seconds=7200, horizons={"2h": 7200})


def test_different_settlements_with_different_intervals_use_one_basis_and_no_percent():
    rows = [est(L, "0.0001", NEXT, 14400), est(L - H, "0.0004", T, 28800)]
    x = fc(rows, "estimate")["1h"]
    assert x.basis is Basis.EIGHT_HOUR_EQUIVALENT and (x.change.from_value, x.change.to_value) == (D("0.0004"), D("0.0002"))
    assert x.change.absolute == D("-0.0002") and x.basis_points == -2
    assert x.target_relation is TargetRelation.DIFFERENT_SETTLEMENT and x.change.percent is None and x.caveat


def test_same_settlement_sign_change_has_no_percent():
    x = fc([est(L, "-0.0001"), est(L - H, "0.0001")], "estimate")["1h"]
    assert x.target_relation is TargetRelation.SAME_SETTLEMENT and x.change.percent is None
    assert "same strict sign" in x.percent_reason and x.change.absolute == D("-0.0002")


def test_estimate_missing_rate_or_interval_and_contradictory_target():
    assert fc([est(L, None), est(L - H, "0.0001")], "estimate")["1h"].status is S.MISSING_VALUE
    no_interval = fc([est(L, "0.0001", interval=None), est(L - H, "0.0001")], "estimate")["1h"]
    assert no_interval.status is S.MISSING_VALUE and "interval is unknown" in no_interval.reason
    contradictory = fc([est(L, "0.0001", funding_time=L - timedelta(seconds=1)), est(L - H, "0.0001")], "estimate")["1h"]
    assert contradictory.status is S.INVALID and "before it was observed" in contradictory.reason


def test_estimate_freshness_duplicates_and_look_ahead():
    assert fc([est(AS_OF - timedelta(seconds=1800), "0.0001"), est(AS_OF - timedelta(seconds=5400), "0.0001")],
              "estimate")["1h"].status is S.OK  # age == limit
    stale = fc([est(AS_OF - timedelta(seconds=1801), "0.0001")], "estimate")["1h"]
    assert stale.status is S.STALE
    dup_latest = fc([est(L, "0.0001"), est(L, "0.0002"), est(L - H, "0.0001")], "estimate")
    assert all(x.status is S.INVALID for x in dup_latest.values())
    dup_start = fc([est(L, "0.0001"), est(L - H, "0.0002"), est(L - H, "0.0003"), est(L - H - timedelta(seconds=60), "0.1")],
                   "estimate")["1h"]
    assert dup_start.status is S.INVALID and "start" in dup_start.reason  # the older one is NOT used instead
    future = [est(L, "0.0001"), est(L - H, "0.0002"), est(AS_OF + timedelta(seconds=1), "0.5"),
              replace(est(L + timedelta(seconds=30), "0.7"), available_at=AS_OF + timedelta(seconds=1))]
    x = fc(future, "estimate")["1h"]
    assert x.change.to_time == L and x.change.to_value == D("0.0001") and x.rejected == {"points_not_available": 2}


def test_results_do_not_depend_on_input_order():
    assert fc(_estimates(), "estimate") == fc(list(reversed(_estimates())), "estimate")
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    assert fc(rows) == fc(list(reversed(rows)))


def test_as_dict_carries_meaning_reference_and_no_annualisation():
    d = fc(_estimates(), "estimate")["24h"].as_dict()
    assert d["status"] == "OK" and d["target_relation"] == "DIFFERENT_SETTLEMENT" and d["caveat"]
    assert d["payment_convention_reference"] == PAYMENT_CONVENTION_REFERENCE
    assert "General reference only, not a guarantee" in d["payment_convention_reference"]
    assert "Not a signal" in d["meaning"] and d["latest"]["sign"] == "POSITIVE" and d["basis"] == "raw"
    assert "annual" not in repr(d).lower()  # D4: no annualised value anywhere


# ------------------------------------------------------------------ settled coverage: off-grid rows (audit M1)


def test_settled_off_grid_row_never_fills_a_missing_settlement():
    rows = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    del rows[1]  # T-16h is missing from storage
    rows.append(settled(T - 20 * H, "0.0005"))  # audit case: an off-grid row that also claims an 8 h interval
    x = fc(rows)["24h"]
    assert x.status is S.OK  # D5: coverage never changes the status
    c = x.coverage
    assert (c["interval_seconds"], c["expected"], c["present"], c["ambiguous"], c["missing"]) == (28800, 4, 3, 0, 1)
    assert c["missing_times"] == [T - 16 * H] and c["fraction"] == D("0.75")
    assert (c["off_grid"], c["off_grid_times"]) == (1, [T - 20 * H])
    assert c["gaps"] == [{"from": T - 24 * H, "to": T - 8 * H, "seconds": 57600}]  # off-grid row is no stepping stone


def test_settled_off_grid_row_without_a_missing_settlement():
    base = settlements(["0.0004", "0.0003", "0.0002", "0.0001"])
    x = fc(base + [settled(T - 20 * H, "0.0005")])["24h"]
    c = x.coverage
    assert (c["expected"], c["present"], c["missing"], c["fraction"], c["off_grid"]) == (4, 4, 0, 1, 1)
    assert c["missing_times"] == [] and c["gaps"] == [] and x.change == fc(base)["24h"].change
    assert fc(base)["24h"].coverage["off_grid"] == 0


def test_settled_coverage_without_a_known_window_interval_makes_no_grid_claims():
    rows = [settled(T - 24 * H, "0.0004", 28800), settled(T - 16 * H, "0.0003", 28800),
            settled(T - 8 * H, "0.0003", 28800), settled(T - 4 * H, "0.0002", 14400), settled(T, "0.0001", 14400)]
    c = fc(rows)["24h"].coverage
    assert c["interval_seconds"] is None and c["present"] == 5 and c["reason"]
    assert all(c[k] is None for k in ("expected", "missing", "missing_times", "off_grid", "off_grid_times",
                                      "fraction", "gaps"))


def test_settled_coverage_stays_bounded_and_order_independent_under_random_off_grid_noise():
    rng = random.Random(7_503)
    checked = 0
    for _ in range(300):
        rows = [r for r in settlements(["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"])
                if r.funding_time in (T, T - 24 * H) or rng.random() < 0.6]
        rows += [settled(T - timedelta(minutes=rng.randint(1, 24 * 60 - 1)), str(rng.randint(-5, 5) / 10000))
                 for _ in range(rng.randint(0, 5))]
        if rng.random() < 0.3:
            rows.append(replace(rng.choice(rows), realized_rate=D("0.0042")))
        shuffled = rows[:]
        rng.shuffle(shuffled)
        r = fc(rows)
        assert r == fc(shuffled)
        x = r["24h"]
        if x.status is not S.OK or x.coverage["expected"] is None:
            continue
        checked += 1
        c = x.coverage
        grid = {T - 8 * H * k for k in range(c["expected"])}
        assert 0 <= c["fraction"] <= 1 and c["missing"] >= 0 and c["off_grid"] >= 0
        assert c["present"] + c["ambiguous"] + c["missing"] == c["expected"]
        assert not set(c["off_grid_times"]) & grid and set(c["missing_times"]) <= grid
        assert all(g["from"] in grid and g["to"] in grid for g in c["gaps"])
    assert checked > 100


# ------------------------------------------------------------------ estimates whose settlement has passed (audit M2)

FT = AS_OF  # the settlement the estimates below predict


def _predicting_ft():
    observed = FT - timedelta(seconds=120)
    return [est(observed, "0.0003", funding_time=FT), est(observed - H, "0.0002", funding_time=FT)]


def test_estimate_one_second_before_its_funding_time_is_still_current():
    x = fc(_predicting_ft(), "estimate", as_of=FT - timedelta(seconds=1))["1h"]
    assert x.status is S.OK and x.to_funding_time == FT and x.latest.funding_time == FT and x.latest.age_seconds == 119


@pytest.mark.parametrize("after", [timedelta(0), timedelta(seconds=1), timedelta(minutes=20)])
def test_estimate_whose_funding_time_is_at_or_before_as_of_is_stale(after):
    as_of = FT + after  # exactly at, one second after, and 20 min after (age still inside the 1800 s limit)
    for x in fc(_predicting_ft(), "estimate", as_of=as_of).values():
        assert x.status is S.STALE and "its target has passed" in x.reason and "not a current estimate" in x.reason
        assert FT.isoformat() in x.reason and as_of.isoformat() in x.reason
        assert x.to_funding_time == FT  # the passed target stays visible ...
        assert x.latest is None and x.change is None and x.coverage is None and x.basis is None  # ... nothing else


def test_estimate_for_a_future_settlement_stays_eligible_for_ok():
    r = fc(_estimates(), "estimate")  # the latest estimate predicts NEXT = T + 8h, after AS_OF
    assert NEXT > AS_OF and all(x.status is S.OK for x in r.values()) and r["1h"].to_funding_time == NEXT
    assert r["24h"].from_funding_time == T - 16 * H < AS_OF  # a START estimate for a past settlement is fine


def test_target_rule_precedence_age_first_and_a_contradictory_target_stays_invalid():
    old = fc([est(FT - timedelta(seconds=4000), "0.0003", funding_time=FT)], "estimate",
             as_of=FT + timedelta(seconds=10))["1h"]
    assert old.status is S.STALE and "old (limit 1800s)" in old.reason and old.to_funding_time is None
    lone = fc([est(L, "0.0001", funding_time=L - timedelta(seconds=1))], "estimate")["1h"]  # no start needed
    assert lone.status is S.INVALID and "before it was observed" in lone.reason


def test_settled_funding_is_not_subject_to_the_estimate_target_rule():
    x = fc(settlements(["0.0004", "0.0003", "0.0002", "0.0001"]))["24h"]
    assert x.status is S.OK and x.to_funding_time == T < AS_OF


# ------------------------------------------------------------------ behaviours that had no test (audit L2, L3)


def test_rows_become_usable_exactly_at_their_availability_time():
    rows = settlements(["0.0005", "0.0004", "0.0003", "0.0002", "0.0001"])  # T-32h ... T, usable from ft + 5 min
    at = fc(rows, as_of=T + GRACE)["24h"]  # available_at == as_of: usable
    assert at.status is S.OK and at.change.to_time == T and at.rejected == {}
    before = fc(rows, as_of=T + GRACE - timedelta(microseconds=1))["24h"]
    assert before.change.to_time == T - 8 * H and before.rejected == {"points_not_available": 1}
    now = fc([est(AS_OF, "0.0002"), est(AS_OF - H, "0.0001")], "estimate")["1h"]  # observed exactly at as_of
    assert now.status is S.OK and now.latest.age_seconds == 0 and now.rejected == {}


def test_the_window_interval_ignores_the_start_settlements_own_interval():
    # the start's 4 h interval describes the period BEFORE the window; inside it the settlements are 8 h apart
    rows = [settled(T - 24 * H, "0.0004", 14400)] + [settled(T - k * 8 * H, "0.0002", 28800) for k in (2, 1, 0)]
    x = fc(rows)["24h"]
    c = x.coverage
    assert x.status is S.OK and x.basis is Basis.EIGHT_HOUR_EQUIVALENT  # the two ends differ: one basis
    assert (c["interval_seconds"], c["expected"], c["present"], c["missing"], c["fraction"]) == (28800, 4, 4, 0, 1)


def test_settled_window_interval_is_inferred_from_stored_rows_only():
    # documented limitation: with only the start (8 h) and the latest (4 h) stored, the grid is that of 4 h
    c = fc([settled(T - 24 * H, "0.0004", 28800), settled(T, "0.0002", 14400)])["24h"].coverage
    assert (c["interval_seconds"], c["expected"], c["present"], c["missing"]) == (14400, 7, 2, 5)
    assert c["fraction"] == rounded(lambda: D(2) / 7)


def test_a_rounded_from_end_is_flagged():
    rows = [settled(T - 24 * H, "0.0001", 21600)] + [settled(T - k * 8 * H, "0.0004", 28800) for k in (2, 1, 0)]
    x = fc(rows)["24h"]
    eq_from = rounded(lambda: D("0.0001") * 28800 / 21600)  # x 4/3: not a terminating decimal
    assert x.basis is Basis.EIGHT_HOUR_EQUIVALENT and x.rounded_endpoints == ("from",)
    assert (x.change.from_value, x.change.to_value) == (eq_from, D("0.0004"))
    assert x.latest.rate_8h_equivalent_rounded is False and x.as_dict()["rounded_endpoints"] == ["from"]


def test_settled_listings_are_capped_newest_first_while_the_counts_stay_complete():
    hourly = settlements(["0.0001"] * 25, every=1)  # T-24h ... T, 1 h funding
    kept = [r for i, r in enumerate(hourly) if not 1 <= i <= 12]  # T-23h ... T-12h missing: 12 grid points
    noise = [settled(T - k * H - timedelta(minutes=30), "0.0002", 3600) for k in range(12)]  # 12 off-grid rows
    x = fc(kept + noise)["24h"]
    c = x.coverage
    assert x.status is S.OK
    assert (c["interval_seconds"], c["expected"], c["present"], c["missing"], c["off_grid"]) == (3600, 25, 13, 12, 12)
    assert c["missing_times"] == [T - (12 + k) * H for k in range(10)]
    assert c["off_grid_times"] == [T - k * H - timedelta(minutes=30) for k in range(10)]


def test_estimate_coverage_counts_duplicated_observations_as_ambiguous_not_as_observations():
    base = fc(_estimates(), "estimate")["1h"]
    dup = [est(L - timedelta(minutes=30), "0.0005"), est(L - timedelta(minutes=30), "0.0006")]
    x = fc(_estimates() + dup, "estimate")["1h"]
    assert x.status is S.OK and x.change == base.change and x.rejected == {"points_duplicate": 2}
    c = x.coverage
    assert (c["observations"], c["ambiguous"], c["max_gap_seconds"]) == (3, 1, 3600 - 60)


def test_an_estimate_observed_exactly_at_its_own_funding_time_is_valid():
    start = est(L - H, "0.0002", funding_time=L - H)  # observed exactly at the settlement it predicts
    x = fc([est(L, "0.0003"), start], "estimate")["1h"]
    assert x.status is S.OK and x.from_funding_time == L - H and x.target_relation is TargetRelation.DIFFERENT_SETTLEMENT
    latest = fc([est(L, "0.0003", funding_time=L), est(L - H, "0.0002", funding_time=L)], "estimate")["1h"]
    assert latest.status is S.STALE and "its target has passed" in latest.reason  # not INVALID: not before it


def test_an_estimate_start_without_a_rate_is_missing_value():
    x = fc([est(L, "0.0003"), est(L - H, None)], "estimate")["1h"]
    assert x.status is S.MISSING_VALUE and "the start estimate row" in x.reason and "has no rate" in x.reason
    assert x.change is None and x.latest is None
