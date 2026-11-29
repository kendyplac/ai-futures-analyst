"""Stage 7.5-A: overview data contract and time alignment. Pure unit tests; SYNTHETIC data; no network, no DB."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.derivatives.alignment import (
    COMPONENTS,
    CONTRACT_VERSION,
    HORIZONS,
    OVERVIEW_KEYS,
    UNALIGNABLE_COMPONENTS,
    AlignmentReport,
    ComponentStatus,
    DataState,
    align,
    candle_end,
    map_timeframe,
    select_buckets,
    state_from_freshness,
)
from app.derivatives.freshness import FreshnessStatus, assess
from app.derivatives.models import TimingError
from app.derivatives.open_interest import history_source
from app.derivatives.repository import DerivativesRepository
from app.market_data.okx import OkxSwapAdapter
from app.market_data.timeframes import Timeframe

H = timedelta(hours=1)
MS = timedelta(milliseconds=1)
T0 = datetime(2026, 11, 28, 10, tzinfo=UTC)


@dataclass
class Bucket:
    period_start: datetime
    period_end: datetime
    available_at: datetime
    is_final: bool = True


@dataclass
class Candle:
    open_time: datetime
    close_time: datetime
    is_final: bool = True
    close: int = 100  # a value field: candles differing in it are conflicting


def bucket(start, period=H, *, final=True, avail=None):
    end = start + period
    return Bucket(start, end, end if avail is None else avail, final)


def candle(start, tf=Timeframe.H1, *, final=True, close=100):
    return Candle(start, start + tf.delta - MS, final, close)


# ------------------------------------------------------------------ mapping


def test_verified_mappings():
    assert map_timeframe("1H").candle_timeframe is Timeframe.H1
    assert map_timeframe("4H").candle_timeframe is Timeframe.H4
    assert map_timeframe("1Dutc").candle_timeframe is Timeframe.D1
    assert all(map_timeframe(p).aligned and map_timeframe(p).state is DataState.OK for p in ("1H", "4H", "1Dutc"))
    # the mapped candle period equals the OKX bar length
    for p in ("1H", "4H", "1Dutc"):
        assert map_timeframe(p).candle_timeframe.seconds == OkxSwapAdapter.OI_HISTORY_PERIODS[p]


def test_1d_utc8_is_explicitly_unaligned():
    m = map_timeframe("1D")
    assert m.state is DataState.UNALIGNED and not m.aligned and m.candle_timeframe is None
    assert "UTC+8" in m.reason and "1Dutc" in m.reason


@pytest.mark.parametrize("period", ["snapshot", "5m", "15m", "30m", "2H", "6H", "12H", "1W", "1Wutc", "6Hutc",
                                    "1h", "1d", "1dutc", "4h", "", " 1H", "1H ", "bogus", "1M"])
def test_everything_else_is_unsupported_never_guessed(period):
    m = map_timeframe(period)
    assert m.state is DataState.UNSUPPORTED and m.candle_timeframe is None and not m.aligned
    assert m.reason


def test_align_refuses_unaligned_or_unsupported_mappings():
    for p in ("1D", "5m", "snapshot"):
        with pytest.raises(ValueError, match="cannot align"):
            align([], [], map_timeframe(p), as_of=T0)


def test_horizons_are_the_approved_ones():
    assert HORIZONS == {"1h": 3600, "4h": 14400, "24h": 86400}


# ------------------------------------------------------------------ period_end vs close_time


def test_candle_end_is_exclusive_end_of_inclusive_close_time():
    c = candle(T0)
    assert c.close_time == T0 + H - MS
    assert candle_end(c, Timeframe.H1) == T0 + H
    assert candle_end(Candle(T0, T0 + H, True), Timeframe.H1) is None  # close_time must be end - 1 ms
    assert candle_end(Candle(T0, T0 + 2 * H - MS, True), Timeframe.H1) is None  # wrong length


def test_bucket_pairs_with_the_candle_that_ends_at_period_end_not_the_one_opening_then():
    # OI bucket labelled 10:00 (period 10:00-11:00, available 11:00)
    b = bucket(T0)
    ending = candle(T0)  # 10:00-11:00 (ends when the bucket ends)
    opening = candle(T0 + H)  # 11:00-12:00 (opens when the bucket ends)
    r = align([b], [opening, ending], map_timeframe("1H"), as_of=T0 + 3 * H)
    assert len(r.pairs) == 1 and r.pairs[0].candle is ending and r.pairs[0].time == T0 + H
    # only the candle that opens at period_end exists -> no pair (never matched by open_time)
    r = align([b], [opening], map_timeframe("1H"), as_of=T0 + 3 * H)
    assert r.pairs == [] and r.unmatched_buckets == [T0 + H]
    # only the candle of the previous hour exists (it ended when this bucket started): no pair, no shift
    r = align([b], [candle(T0 - H)], map_timeframe("1H"), as_of=T0 + 3 * H)
    assert r.pairs == [] and r.unmatched_buckets == [T0 + H]


@pytest.mark.parametrize("okx,tf,period", [("4H", Timeframe.H4, 4 * H), ("1Dutc", Timeframe.D1, 24 * H)])
def test_other_aligned_periods(okx, tf, period):
    start = datetime(2026, 11, 27, tzinfo=UTC)
    r = align([bucket(start, period)], [candle(start, tf)], map_timeframe(okx), as_of=start + 3 * period)
    assert len(r.pairs) == 1 and r.pairs[0].time == start + period
    # a 1h candle is not a 4h / 1d candle: wrong length is inconsistent for the mapped timeframe
    r = align([bucket(start, period)], [candle(start, Timeframe.H1)], map_timeframe(okx), as_of=start + 3 * period)
    assert r.pairs == [] and r.candles_inconsistent == 1


# ------------------------------------------------------------------ point-in-time safety


def test_bucket_not_used_before_available_at():
    b = bucket(T0, avail=T0 + H + timedelta(minutes=5))  # final bucket received 5 min after its end
    c = candle(T0)
    early = align([b], [c], map_timeframe("1H"), as_of=T0 + H + timedelta(minutes=1))
    assert early.pairs == [] and early.buckets_not_available == 1 and early.unmatched_buckets == []
    ok = align([b], [c], map_timeframe("1H"), as_of=T0 + H + timedelta(minutes=5))
    assert len(ok.pairs) == 1


def test_candle_closing_after_as_of_is_excluded():
    c = candle(T0)  # close_time = 10:59:59.999
    b = bucket(T0, avail=T0)  # artificially early availability must not help
    for as_of in (T0 + H - MS - MS, T0 + H - MS):  # as_of before / exactly at close_time
        r = align([b], [c], map_timeframe("1H"), as_of=as_of)
        assert r.pairs == [], as_of
        assert r.candles_after_as_of == 1
    r = align([b], [c], map_timeframe("1H"), as_of=T0 + H)
    assert len(r.pairs) == 1 and r.candles_after_as_of == 0


def test_candle_flagged_final_but_closing_after_as_of_is_still_excluded():
    c = candle(T0 + H)  # flagged final, but ends 12:00
    r = align([bucket(T0 + H, avail=T0)], [c], map_timeframe("1H"), as_of=T0 + H + timedelta(minutes=30))
    assert r.pairs == [] and r.candles_after_as_of == 1


def test_provisional_rows_are_never_paired():
    r = align([bucket(T0, final=False)], [candle(T0)], map_timeframe("1H"), as_of=T0 + 2 * H)
    assert r.pairs == [] and r.buckets_not_final == 1
    r = align([bucket(T0)], [candle(T0, final=False)], map_timeframe("1H"), as_of=T0 + 2 * H)
    assert r.pairs == [] and r.candles_not_final == 1


def test_historical_as_of_ignores_later_information():
    buckets = [bucket(T0 + i * H) for i in range(6)]
    candles = [candle(T0 + i * H) for i in range(6)]
    m = map_timeframe("1H")
    past = align(buckets, candles, m, as_of=T0 + 3 * H)  # knows buckets/candles ending <= 13:00
    assert [p.time for p in past.pairs] == [T0 + H, T0 + 2 * H, T0 + 3 * H]
    assert past.buckets_not_available == 3 and past.candles_after_as_of == 3
    later = align(buckets, candles, m, as_of=T0 + 10 * H)
    assert [p.time for p in later.pairs[:3]] == [p.time for p in past.pairs]  # the past is not rewritten
    assert len(later.pairs) == 6


def test_no_interpolation_or_forward_fill():
    buckets = [bucket(T0 + i * H) for i in range(4)]
    candles = [candle(T0), candle(T0 + 3 * H)]  # candles of 11:00 and 12:00 are missing
    r = align(buckets, candles, map_timeframe("1H"), as_of=T0 + 10 * H)
    assert [p.time for p in r.pairs] == [T0 + H, T0 + 4 * H]
    assert r.unmatched_buckets == [T0 + 2 * H, T0 + 3 * H]
    r = align([bucket(T0 + 2 * H)], [candle(T0)], map_timeframe("1H"), as_of=T0 + 10 * H)  # older candle exists
    assert r.pairs == [] and r.unmatched_buckets == [T0 + 3 * H]


def test_missing_data_and_empty_inputs():
    m = map_timeframe("1H")
    assert align([], [], m, as_of=T0).as_dict()["pairs"] == 0
    assert align([bucket(T0)], [], m, as_of=T0 + 2 * H).unmatched_buckets == [T0 + H]
    assert align([], [candle(T0)], m, as_of=T0 + 2 * H).pairs == []


def test_point_records_have_no_interval_to_align():
    point = Bucket(None, None, T0, True)
    r = align([point], [candle(T0)], map_timeframe("1H"), as_of=T0 + 2 * H)
    assert r.pairs == [] and r.buckets_not_interval == 1 and r.buckets_not_available == 0
    half = Bucket(T0, None, T0, True)  # inconsistent (start without end): also never aligned
    assert align([half], [candle(T0)], map_timeframe("1H"), as_of=T0 + 2 * H).buckets_not_interval == 1


def test_naive_timestamps_are_rejected():
    with pytest.raises(TimingError):
        align([], [], map_timeframe("1H"), as_of=datetime(2026, 11, 28, 10))
    with pytest.raises(TimingError):
        align([bucket(T0.replace(tzinfo=None))], [], map_timeframe("1H"), as_of=T0 + 2 * H)


def test_input_order_does_not_matter():
    buckets = [bucket(T0 + i * H) for i in range(4)]
    candles = [candle(T0 + i * H) for i in range(4)]
    a = align(buckets, candles, map_timeframe("1H"), as_of=T0 + 10 * H)
    b = align(buckets[::-1], candles[::-1], map_timeframe("1H"), as_of=T0 + 10 * H)
    assert [p.time for p in a.pairs] == [p.time for p in b.pairs] == sorted(p.time for p in a.pairs)


def test_alignment_with_real_repository_rows_uses_period_end_and_available_at(engine):
    """Rows as the repository returns them (ORM) work as buckets; as_of filtering happens in both layers."""
    from app.derivatives.models import OpenInterestRecord, Timing
    from app.derivatives.units import contracts

    repo = DerivativesRepository(engine)
    grace = timedelta(seconds=300)
    for i in range(3):
        start = T0 + i * H
        t = Timing.interval(start, start + H, start + H + timedelta(minutes=6), finality_grace=grace)
        repo.save([OpenInterestRecord("okx", "BTC-USDT-SWAP", history_source("1H"), t, oi_contracts=contracts(1000 + i))])
    as_of = T0 + 2 * H + timedelta(minutes=10)  # the third bucket (ends 13:00) is not yet known
    rows = repo.query("open_interest", exchange="okx", symbol="BTC-USDT-SWAP", as_of=as_of,
                      filters={"source": history_source("1H"), "period_seconds": 3600})
    assert len(rows) == 2
    candles = [candle(T0 + i * H) for i in range(3)]
    r = align(rows, candles, map_timeframe("1H"), as_of=as_of)
    assert [p.time for p in r.pairs] == [T0 + H, T0 + 2 * H]
    assert all(p.bucket.available_at <= as_of for p in r.pairs)


# ------------------------------------------------------------------ M-1: bucket duration


def test_bucket_length_must_equal_the_mapped_timeframe():
    t4 = datetime(2026, 11, 28, 8, tzinfo=UTC)
    four_h_candle = candle(t4, Timeframe.H4)  # 08:00-12:00
    one_h_bucket = bucket(t4 + 3 * H, H)  # 11:00-12:00: ends when the 4h candle ends
    r = align([one_h_bucket], [four_h_candle], map_timeframe("4H"), as_of=t4 + 6 * H)
    assert r.pairs == [] and r.buckets_wrong_length == 1 and r.unmatched_buckets == []
    # the matching 4h bucket pairs
    r = align([bucket(t4, 4 * H)], [four_h_candle], map_timeframe("4H"), as_of=t4 + 6 * H)
    assert len(r.pairs) == 1 and r.buckets_wrong_length == 0
    # and the mirror case: a 4h bucket with the 1H mapping and a 1h candle ending at the same instant
    r = align([bucket(t4, 4 * H)], [candle(t4 + 3 * H)], map_timeframe("1H"), as_of=t4 + 6 * H)
    assert r.pairs == [] and r.buckets_wrong_length == 1


@pytest.mark.parametrize("length", [timedelta(minutes=59, seconds=59), H + MS, 2 * H, timedelta(0), -H])
def test_any_length_other_than_exactly_one_timeframe_is_rejected(length):
    b = Bucket(T0, T0 + length, T0 + H, True)
    r = align([b], [candle(T0)], map_timeframe("1H"), as_of=T0 + 3 * H)
    assert r.pairs == [] and r.buckets_wrong_length == 1


def test_length_is_checked_before_finality_and_availability_are_counted():
    b = Bucket(T0, T0 + 2 * H, T0 + 5 * H, False)  # wrong length AND provisional AND not yet available
    r = align([b], [], map_timeframe("1H"), as_of=T0 + H)
    assert (r.buckets_wrong_length, r.buckets_not_final, r.buckets_not_available) == (1, 0, 0)


# ------------------------------------------------------------------ M-2: deterministic duplicates


def _outcome(r):
    d = r.as_dict()
    d["pair_candles"] = [(p.time, p.candle.close) for p in r.pairs]
    return d


def test_conflicting_duplicate_candles_are_ambiguous_in_both_input_orders():
    b = bucket(T0)
    c1, c2 = candle(T0, close=100), candle(T0, close=999)
    a = align([b], [c1, c2], map_timeframe("1H"), as_of=T0 + 2 * H)
    z = align([b], [c2, c1], map_timeframe("1H"), as_of=T0 + 2 * H)
    assert _outcome(a) == _outcome(z)
    assert a.pairs == [] and a.candles_conflicting == 2 and a.ambiguous_candle_ends == [T0 + H]
    assert a.buckets_ambiguous_candle == 1 and a.unmatched_buckets == [] and a.candles_duplicate == 0


def test_identical_duplicate_candles_are_merged_deterministically():
    b = bucket(T0)
    c1, c2 = candle(T0, close=100), candle(T0, close=100)
    a = align([b], [c1, c2], map_timeframe("1H"), as_of=T0 + 2 * H)
    z = align([b], [c2, c1], map_timeframe("1H"), as_of=T0 + 2 * H)
    assert _outcome(a) == _outcome(z)
    assert len(a.pairs) == 1 and a.candles_duplicate == 1 and a.candles_conflicting == 0
    assert a.pairs[0].candle.close == 100


def test_three_candles_two_identical_one_different_is_still_ambiguous():
    cs = [candle(T0, close=1), candle(T0, close=1), candle(T0, close=2)]
    for order in (cs, cs[::-1], [cs[1], cs[2], cs[0]]):
        r = align([bucket(T0)], order, map_timeframe("1H"), as_of=T0 + 2 * H)
        assert r.pairs == [] and r.candles_conflicting == 3


def test_a_provisional_copy_is_not_a_conflict_with_the_final_candle():
    for order in ([candle(T0, close=1), candle(T0, final=False, close=2)],
                  [candle(T0, final=False, close=2), candle(T0, close=1)]):
        r = align([bucket(T0)], order, map_timeframe("1H"), as_of=T0 + 2 * H)
        assert len(r.pairs) == 1 and r.pairs[0].candle.close == 1 and r.candles_conflicting == 0


def test_duplicate_buckets_with_the_same_period_end_are_reported_and_not_paired():
    b1, b2 = Bucket(T0, T0 + H, T0 + H), Bucket(T0, T0 + H, T0 + H + timedelta(minutes=1))  # differ in availability
    for order in ([b1, b2], [b2, b1]):
        r = align(order, [candle(T0)], map_timeframe("1H"), as_of=T0 + 2 * H)
        assert r.pairs == [] and r.buckets_duplicate == 2 and r.ambiguous_bucket_ends == [T0 + H]
        assert r.unmatched_buckets == []
    # identical copies are reported too (they cannot be told apart generically): never silently dropped
    r = align([bucket(T0), bucket(T0)], [candle(T0)], map_timeframe("1H"), as_of=T0 + 2 * H)
    assert r.pairs == [] and r.buckets_duplicate == 2


def test_a_duplicate_only_counts_among_usable_buckets():
    provisional_twin = bucket(T0, final=False)
    for order in ([bucket(T0), provisional_twin], [provisional_twin, bucket(T0)]):
        r = align(order, [candle(T0)], map_timeframe("1H"), as_of=T0 + 2 * H)
        assert len(r.pairs) == 1 and r.buckets_duplicate == 0 and r.buckets_not_final == 1


def test_duplicate_handling_is_independent_of_other_buckets_and_input_order():
    buckets = [bucket(T0), bucket(T0), bucket(T0 + H), bucket(T0 + 2 * H)]
    candles = [candle(T0, close=1), candle(T0, close=2), candle(T0 + H), candle(T0 + 2 * H, close=5)]
    first = _outcome(align(buckets, candles, map_timeframe("1H"), as_of=T0 + 10 * H))
    for order_b, order_c in ((buckets[::-1], candles), (buckets, candles[::-1]), (buckets[::-1], candles[::-1])):
        assert _outcome(align(order_b, order_c, map_timeframe("1H"), as_of=T0 + 10 * H)) == first
    assert [t for t, _ in first["pair_candles"]] == [T0 + 2 * H, T0 + 3 * H]
    assert first["buckets_duplicate"] == 2 and first["candles_conflicting"] == 2


# ------------------------------------------------------------------ fail-closed inputs


@dataclass
class NoEnd:
    period_start: datetime = T0
    available_at: datetime = T0
    is_final: bool = True


@dataclass
class NoFinal:
    open_time: datetime = T0
    close_time: datetime = T0 + H - MS


@pytest.mark.parametrize("buckets,candles,attr", [
    ([NoEnd()], [], "period_end"),
    ([], [NoFinal()], "is_final"),
    ([object()], [], "period_start"),
])
def test_missing_required_attributes_fail_closed(buckets, candles, attr):
    with pytest.raises(ValueError, match=attr):
        align(buckets, candles, map_timeframe("1H"), as_of=T0 + 2 * H)


def test_a_candle_without_is_final_is_not_assumed_final():
    with pytest.raises(ValueError, match="is_final"):
        align([bucket(T0)], [NoFinal()], map_timeframe("1H"), as_of=T0 + 2 * H)


# ------------------------------------------------------------------ contract


def test_contract_constants_are_stable():
    assert CONTRACT_VERSION == 1
    assert COMPONENTS == ("funding", "open_interest", "long_short", "liquidations", "price")
    assert OVERVIEW_KEYS[0] == "contract_version" and "price_alignment" in OVERVIEW_KEYS
    assert {s.value for s in DataState} == {"OK", "NO_DATA", "STALE", "PARTIAL", "UNSUPPORTED", "UNALIGNED"}


def test_freshness_statuses_map_one_to_one():
    as_of = T0
    cases = {
        FreshnessStatus.OK: assess(as_of=as_of, max_age_seconds=60, latest_event_time=as_of),
        FreshnessStatus.STALE: assess(as_of=as_of, max_age_seconds=60, latest_event_time=as_of - H),
        FreshnessStatus.PARTIAL: assess(as_of=as_of, max_age_seconds=60, latest_event_time=as_of,
                                        coverage=0.1, min_coverage=0.9),
        FreshnessStatus.NO_DATA: assess(as_of=as_of, max_age_seconds=60),
        FreshnessStatus.UNSUPPORTED: assess(as_of=as_of, max_age_seconds=60, supported=False),
    }
    for status, fresh in cases.items():
        assert fresh.status is status and state_from_freshness(fresh).value == status.value
    no = ComponentStatus.from_freshness("funding", cases[FreshnessStatus.NO_DATA])
    assert no.state is DataState.NO_DATA and no.age_seconds is None and no.latest_event_time is None
    stale = ComponentStatus.from_freshness("price", cases[FreshnessStatus.STALE])
    assert stale.state is DataState.STALE and stale.age_seconds == 3600 and "old" in stale.reason
    assert set(stale.as_dict()) == {"name", "state", "reason", "latest_event_time", "age_seconds"}


def test_component_status_validation():
    with pytest.raises(ValueError):
        ComponentStatus("nonsense", DataState.OK)
    with pytest.raises(ValueError):
        ComponentStatus("price", "BOGUS")
    with pytest.raises(ValueError, match="NO_DATA"):
        ComponentStatus("price", DataState.NO_DATA, "none", age_seconds=0.0)  # NO_DATA never carries an age
    with pytest.raises(ValueError, match="NO_DATA"):
        ComponentStatus("price", DataState.NO_DATA, "none", latest_event_time=T0)
    assert ComponentStatus("price", DataState.NO_DATA, "no candles").age_seconds is None


def test_ok_stale_partial_require_a_time_and_an_age():
    for state in (DataState.OK, DataState.STALE, DataState.PARTIAL):
        reason = None if state is DataState.OK else "why"
        with pytest.raises(ValueError, match="needs latest_event_time"):
            ComponentStatus("price", state, reason)
        with pytest.raises(ValueError, match="needs latest_event_time"):
            ComponentStatus("price", state, reason, latest_event_time=T0)
        with pytest.raises(ValueError, match="needs latest_event_time"):
            ComponentStatus("price", state, reason, age_seconds=1.0)
        assert ComponentStatus("price", state, reason, T0, 0.0).state is state  # an age of 0 WITH data is fine


@pytest.mark.parametrize("age", [-1.0, -0.001, float("nan"), float("inf"), True, "5"])
def test_age_must_be_a_finite_non_negative_number(age):
    with pytest.raises(ValueError, match="age_seconds"):
        ComponentStatus("price", DataState.OK, None, T0, age)


def test_every_state_but_ok_needs_a_reason_and_times_are_utc():
    for state in (DataState.NO_DATA, DataState.UNSUPPORTED, DataState.UNALIGNED, DataState.STALE, DataState.PARTIAL):
        for blank in (None, "", "  "):
            with pytest.raises(ValueError, match="needs a reason"):
                ComponentStatus("open_interest", state, blank, T0 if state in (DataState.STALE, DataState.PARTIAL) else None,
                                1.0 if state in (DataState.STALE, DataState.PARTIAL) else None)
    with pytest.raises(TimingError):  # naive latest_event_time is rejected
        ComponentStatus("price", DataState.OK, None, T0.replace(tzinfo=None), 1.0)
    local = datetime(2026, 11, 28, 12, tzinfo=timezone(timedelta(hours=2)))
    assert ComponentStatus("price", DataState.OK, None, local, 1.0).latest_event_time == T0


def test_unaligned_only_applies_to_bar_series_components():
    assert UNALIGNABLE_COMPONENTS == ("open_interest", "long_short")
    for name in UNALIGNABLE_COMPONENTS:
        assert ComponentStatus(name, "UNALIGNED", "1D is UTC+8").state is DataState.UNALIGNED
    for name in ("funding", "liquidations", "price"):
        with pytest.raises(ValueError, match="UNALIGNED applies"):
            ComponentStatus(name, "UNALIGNED", "x")


def test_ok_means_aligned_for_a_mapping_and_fresh_for_a_component():
    assert map_timeframe("1H").state is DataState.OK and map_timeframe("1H").aligned
    assert not map_timeframe("1D").aligned and not map_timeframe("5m").aligned


def test_report_is_serialisable_shape():
    d = AlignmentReport().as_dict()
    assert d["pairs"] == 0 and d["unmatched_buckets"] == [] and d["ambiguous_bucket_ends"] == []
    assert {"buckets_wrong_length", "buckets_duplicate", "candles_conflicting", "buckets_not_interval"} <= set(d)


# ------------------------------------------------------------------ select_buckets (shared with the OI analytics)


def test_select_buckets_mixed_input_selection_and_counters():
    as_of = T0 + 10 * H
    good_a, good_a_again, good_b = bucket(T0 + 3 * H), bucket(T0 + 3 * H), bucket(T0 + 4 * H)
    bad = [Bucket(None, None, T0, True),  # not an interval
           bucket(T0, 4 * H),  # 4 h long: wrong length
           bucket(T0 + 5 * H, final=False),  # provisional
           bucket(T0 + 5 * H, avail=as_of + MS),  # available after as_of
           bucket(T0 + 10 * H),  # ends after as_of
           Bucket(T0 + 10 * H, T0 + 11 * H, T0 + 9 * H, True)]  # corrupt: available_at < period_end > as_of
    report = AlignmentReport()
    kept = select_buckets([*bad, good_a, good_b, good_a_again], H, as_of, report)
    assert type(kept) is dict
    assert kept == {T0 + 4 * H: [good_a, good_a_again], T0 + 5 * H: [good_b]}  # duplicates stay grouped
    assert (report.buckets_not_interval, report.buckets_wrong_length, report.buckets_not_final,
            report.buckets_not_available) == (1, 1, 1, 3)
    assert report.buckets_duplicate == 0 and report.pairs == [] and report.ambiguous_bucket_ends == []
    reordered = select_buckets([good_a_again, good_b, *reversed(bad), good_a], H, as_of, AlignmentReport())
    assert set(reordered) == set(kept) and {id(x) for x in reordered[T0 + 4 * H]} == {id(good_a), id(good_a_again)}


def test_select_buckets_boundary_and_corrupt_bucket():
    as_of = T0 + 5 * H
    on_boundary = bucket(T0 + 4 * H)  # ends exactly at as_of, available then
    one_ms_late = bucket(T0 + 4 * H, avail=as_of + MS)  # same slot, published 1 ms after as_of
    corrupt = Bucket(T0 + 5 * H, T0 + 6 * H, T0 + 4 * H, True)  # available_at < period_end, period_end > as_of
    report = AlignmentReport()
    assert select_buckets([on_boundary, one_ms_late, corrupt], H, as_of, report) == {as_of: [on_boundary]}
    assert report.buckets_not_available == 2


def test_select_buckets_requires_aware_as_of_and_normalises_to_utc():
    rows = [bucket(T0), bucket(T0 + H)]  # end at T0+1h and T0+2h
    as_of = T0 + 2 * H
    expected = select_buckets(rows, H, as_of, AlignmentReport())
    assert set(expected) == {T0 + H, T0 + 2 * H}
    assert select_buckets(rows, H, as_of.astimezone(timezone(timedelta(hours=-5))), AlignmentReport()) == expected
    with pytest.raises(TimingError):
        select_buckets(rows, H, datetime(2026, 11, 28, 12), AlignmentReport())  # noqa: DTZ001 - naive on purpose
    naive_row = Bucket(T0, T0 + H, datetime(2026, 11, 28, 11), True)  # noqa: DTZ001
    with pytest.raises(TimingError):
        select_buckets([naive_row], H, as_of, AlignmentReport())


def test_select_buckets_fails_closed_and_takes_any_positive_timedelta():
    class Bare:
        pass

    with pytest.raises(ValueError, match="bucket row Bare lacks required attribute"):
        select_buckets([Bare()], H, T0, AlignmentReport())
    for bad in (timedelta(0), -H, 3600, Timeframe.H1):
        with pytest.raises(ValueError, match="positive timedelta"):
            select_buckets([], bad, T0, AlignmentReport())
    day = bucket(datetime(2026, 11, 3, 16, tzinfo=UTC), 24 * H)  # an OKX 1D (UTC+8) bucket, not a candle size
    assert select_buckets([day], 24 * H, datetime(2026, 11, 4, 17, tzinfo=UTC), AlignmentReport()) == {day.period_end: [day]}
    assert select_buckets([day], H, datetime(2026, 11, 4, 17, tzinfo=UTC), r := AlignmentReport()) == {}
    assert r.buckets_wrong_length == 1
