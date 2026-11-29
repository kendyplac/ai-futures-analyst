"""Stage 7.5-B.2: long/short ratio change over 1h/4h/24h. Pure unit tests; SYNTHETIC data; no network, no DB."""

import random
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.derivatives.horizon_change import ChangeStatus as S
from app.derivatives.horizon_change import Direction
from app.derivatives.long_short import DATASETS, dataset_periods, series_source
from app.derivatives.long_short_analytics import SHARE_OF, shares
from app.derivatives.long_short_changes import long_short_changes
from app.derivatives.models import TimingError
from app.derivatives.units import exact, rounded

H = timedelta(hours=1)
MS = timedelta(milliseconds=1)
AS_OF = datetime(2026, 11, 3, tzinfo=UTC)


@dataclass
class Row:
    period_start: datetime
    period_end: datetime
    available_at: datetime
    is_final: bool = True
    ratio: object = None
    exchange: str = "okx"
    symbol: str = "BTC-USDT-SWAP"
    scope: str = "instrument"
    metric: str = "accounts"
    source: str = "okx_rubik_ls_contract_1H"
    period_seconds: int = 3600


def D(x):
    return Decimal(str(x))


def series(values, dataset="accounts", period="1H", *, last=AS_OF, symbol="BTC-USDT-SWAP"):
    """Final bars ending at last - (n-1)*bar ... last, one ratio each (oldest first)."""
    spec, seconds = DATASETS[dataset], dataset_periods(dataset)[period]
    bar, n = timedelta(seconds=seconds), len(values)
    out = []
    for i, v in enumerate(values):
        end = last - bar * (n - 1 - i)
        out.append(Row(end - bar, end, end, True, None if v is None else D(v), "okx", symbol, spec.scope.value,
                       spec.metric.value, series_source(dataset, period), seconds))
    return out


def ls(rows, dataset="accounts", period="1H", **kw):
    kw.setdefault("as_of", AS_OF)
    seconds = dataset_periods(dataset).get(period, 3600) if dataset in DATASETS else 3600
    kw.setdefault("max_age_seconds", seconds + 3600)
    return long_short_changes(rows, dataset, period, **kw)


def share(r):
    return rounded(lambda: D(r) / (1 + D(r)))


def short(r):
    return rounded(lambda: 1 / (1 + D(r)))


def pct(old, new):
    return rounded(lambda: (D(new) - D(old)) * 100 / abs(D(old)))


def span(change, hours, *, to=AS_OF):
    assert change.to_time == to and change.from_time == to - hours * H


QUAD = [Decimal(1000 + i * i) / 1000 for i in range(25)]  # unique per bar: a wrong start is visible


# ------------------------------------------------------------------ exact horizons, ratio and shares


def test_every_horizon_uses_its_exact_start_end_value_and_shares():
    r = ls(series(QUAD))
    assert list(r) == ["1h", "4h", "24h"] and all(x.status is S.OK and x.reason is None for x in r.values())
    for name, hours, start in (("1h", 1, D("1.529")), ("4h", 4, D("1.4")), ("24h", 24, D("1"))):
        x = r[name]
        span(x.change, hours)
        assert (x.change.from_value, x.change.to_value) == (start, D("1.576"))
        assert x.change.absolute == D("1.576") - start and x.change.percent == pct(start, "1.576")
        assert x.change.direction is Direction.UP
        s = x.long_share
        assert (s.from_long_share, s.to_long_share) == (share(start), share("1.576"))
        assert (s.from_short_share, s.to_short_share) == (short(start), short("1.576"))
        # exact difference (not the 28-digit default context) of the two 50-digit shares
        assert s.change == exact(lambda s=s: s.to_long_share - s.from_long_share)
        assert s.percentage_points == exact(lambda s=s: s.change * 100)
        assert s.share_of == SHARE_OF["accounts"]
    assert r["24h"].change.percent == D("57.6")
    assert (r["1h"].dataset, r["1h"].period, r["1h"].period_seconds) == ("accounts", "1H", 3600)


def test_share_formula_values_including_zero():
    assert shares(D(1)) == {"long_share": D("0.5"), "short_share": D("0.5")}
    assert shares(D(3)) == {"long_share": D("0.75"), "short_share": D("0.25")}
    zero = shares(D(0))
    assert zero == {"long_share": D(0), "short_share": D(1)} and zero["long_share"].is_zero()


def test_ratio_zero_throughout_gives_exact_zero_long_share_and_no_percent():
    x = ls(series(["0"] * 25))["24h"]
    assert x.status is S.OK and x.change.direction is Direction.FLAT and x.change.absolute == 0
    assert x.change.percent is None  # zero base
    s = x.long_share
    assert (s.from_long_share, s.to_long_share, s.from_short_share, s.to_short_share) == (0, 0, 1, 1)
    assert s.from_long_share.is_zero() and s.to_long_share.is_zero() and s.change == 0 and s.percentage_points == 0


def test_transition_from_zero_to_positive():
    for name in ("1h", "4h", "24h"):
        x = ls(series(["0"] * 24 + ["3"]))[name]
        assert (x.change.from_value, x.change.to_value, x.change.absolute) == (0, 3, 3)
        assert x.change.percent is None and x.change.direction is Direction.UP
        s = x.long_share
        assert (s.from_long_share, s.to_long_share) == (0, D("0.75")) and (s.from_short_share, s.to_short_share) == (1, D("0.25"))
        assert s.change == D("0.75") and s.percentage_points == 75


def test_transition_from_positive_to_zero():
    for name in ("1h", "4h", "24h"):
        x = ls(series(["3"] * 24 + ["0"]))[name]
        assert (x.change.from_value, x.change.to_value, x.change.absolute) == (3, 0, -3)
        assert x.change.percent == -100 and x.change.direction is Direction.DOWN
        s = x.long_share
        assert s.to_long_share == 0 and s.to_long_share.is_zero() and s.to_short_share == 1
        assert s.change == D("-0.75") and s.percentage_points == -75


def test_flat_positive_series():
    x = ls(series(["1.5"] * 25))["4h"]
    assert x.change.direction is Direction.FLAT and x.change.percent == 0 and x.long_share.change == 0


# ------------------------------------------------------------------ datasets, periods, identity


@pytest.mark.parametrize("dataset,period,seconds",
                         [(d, p, s) for d in DATASETS for p, s in sorted(dataset_periods(d).items())])
def test_every_dataset_and_offered_period(dataset, period, seconds):
    n = max(86400 // seconds + 2, 3)
    rows = series([str(i) for i in range(n)], dataset, period)
    r = ls(rows, dataset, period)
    for name, horizon in (("1h", 3600), ("4h", 14400), ("24h", 86400)):
        if horizon % seconds:
            assert r[name].status is S.UNSUPPORTED and "whole number" in r[name].reason and r[name].change is None
        else:
            steps = horizon // seconds
            assert r[name].status is S.OK
            span(r[name].change, horizon // 3600)
            assert (r[name].change.from_value, r[name].change.to_value) == (D(n - 1 - steps), D(n - 1))
            assert r[name].long_share.share_of == SHARE_OF[dataset]


@pytest.mark.parametrize("dataset,period", [("currency_accounts", "15m"), ("currency_accounts", "4H"),
                                            ("accounts", "1h"), ("accounts", "snapshot"), ("top_positions", "")])
def test_periods_a_dataset_does_not_offer_are_unsupported(dataset, period):
    r = ls([], dataset, period)
    assert all(x.status is S.UNSUPPORTED and "is not offered for" in x.reason and x.change is None for x in r.values())


def test_unknown_dataset_is_unsupported():
    r = ls([], "everyone", "1H")
    assert all(x.status is S.UNSUPPORTED and "unknown long/short dataset" in x.reason for x in r.values())


def test_okx_1d_utc8_bars_work_without_candle_alignment():
    last = datetime(2026, 11, 3, 16, tzinfo=UTC)  # a 1D (UTC+8) bar ends at 16:00 UTC
    r = ls(series(["2", "3"], period="1D", last=last), period="1D", as_of=last + H)
    assert r["24h"].status is S.OK and (r["24h"].change.from_time, r["24h"].change.to_time) == (last - 24 * H, last)
    assert r["1h"].status is r["4h"].status is S.UNSUPPORTED


@pytest.mark.parametrize("field,value", [("exchange", "binance"), ("symbol", "ETH-USDT-SWAP"), ("scope", "currency"),
                                         ("metric", "top_trader_accounts"), ("source", "okx_rubik_ls_contract_1Dutc"),
                                         ("period_seconds", 7200)])
def test_mixed_series_rows_are_rejected(field, value):
    rows = series(["1"] * 25)
    rows[7] = replace(rows[7], **{field: value})
    with pytest.raises(ValueError, match=f"mixed long/short series: {field}"):
        ls(rows)


def test_rows_of_another_series_than_requested_are_rejected():
    with pytest.raises(ValueError, match="metric=accounts, requested top_trader_accounts"):
        ls(series(["1"] * 3), "top_accounts", "1H")
    with pytest.raises(ValueError, match="scope=currency, requested instrument"):
        ls(series(["1"] * 3, "currency_accounts", "1H", symbol="BTC"), "accounts", "1H")
    one_d_utc = series(["1"] * 3, period="1Dutc", last=AS_OF)  # same 86400 s, different alignment / source
    with pytest.raises(ValueError, match="source=okx_rubik_ls_contract_1Dutc, requested okx_rubik_ls_contract_1D"):
        ls(one_d_utc, period="1D")
    with pytest.raises(ValueError, match="period_seconds=3600, requested 14400"):
        ls([replace(x, source=series_source("accounts", "4H")) for x in series(["1"] * 3)], period="4H")


# ------------------------------------------------------------------ rejection, staleness, history


def test_provisional_latest_bar_is_rejected_visibly():
    rows = series(QUAD)
    rows[-1].is_final = False
    x = ls(rows)["1h"]
    span(x.change, 1, to=AS_OF - H)
    assert x.status is S.OK and x.change.to_value == QUAD[23] and x.rejected == {"buckets_not_final": 1}
    lone = ls([replace(series(["1"])[0], is_final=False)])["1h"]  # the only bar is provisional
    assert lone.status is S.NO_DATA and "no usable long/short bucket" in lone.reason and "buckets_not_final=1" in lone.reason


def test_wrong_length_bar_is_never_used():
    rows = series([str(i) for i in range(25)])
    rows[-1] = replace(rows[-1], period_start=AS_OF - 4 * H, ratio=D(999))
    x = ls(rows)["1h"]
    span(x.change, 1, to=AS_OF - H)
    assert (x.change.from_value, x.change.to_value) == (D(22), D(23)) and x.rejected == {"buckets_wrong_length": 1}


def test_duplicates_are_invalid_and_never_resolved_by_order():
    rows = series(["1"] * 25)
    rows.append(replace(rows[-1], ratio=D(2)))
    r1, r2 = ls(rows), ls(list(reversed(rows)))
    assert all(x.status is S.INVALID and x.change is None for x in r1.values()) and r1 == r2
    assert r1["1h"].rejected == {"buckets_duplicate": 2}
    identical = series(["1"] * 25)
    identical.append(replace(identical[-1]))
    assert all(x.status is S.INVALID for x in ls(identical).values())
    start_dup = series(QUAD)
    start_dup.append(replace(start_dup[-5], ratio=D(7)))  # the 4h start
    r = ls(start_dup)
    assert r["4h"].status is S.INVALID and "start period" in r["4h"].reason
    assert r["1h"].status is S.OK and r["24h"].status is S.OK


def test_no_data_stale_and_freshness_boundary():
    assert all(x.status is S.NO_DATA and x.change is None for x in ls([]).values())
    stale = ls(series(["1"] * 25, last=AS_OF - 3 * H))
    assert all(x.status is S.STALE and "10800s old (limit 7200s)" in x.reason for x in stale.values())
    assert ls(series(["1"] * 25, last=AS_OF - 2 * H))["1h"].status is S.OK  # age == limit
    assert ls(series(["1"] * 25, last=AS_OF - 2 * H), as_of=AS_OF + timedelta(seconds=1))["1h"].status is S.STALE


def test_limit_below_one_bar_is_refused():
    with pytest.raises(ValueError, match="below one bar"):
        ls(series(["1"] * 3, period="4H"), period="4H", max_age_seconds=7200)
    with pytest.raises(ValueError, match="max_age_seconds"):
        ls([], max_age_seconds=float("nan"))


def test_insufficient_history_and_gaps_are_never_bridged():
    r = ls(series([str(i) for i in range(5)]))
    assert (r["1h"].status, r["4h"].status, r["24h"].status) == (S.OK, S.OK, S.INSUFFICIENT_HISTORY)
    assert (AS_OF - 24 * H).isoformat() in r["24h"].reason and "interpolated" in r["24h"].reason
    rows = [x for x in series(["1"] * 25) if x.period_end != AS_OF - 24 * H]
    rows.append(Row(AS_OF - 26 * H, AS_OF - 25 * H, AS_OF - 25 * H, True, D(5), source=series_source("accounts", "1H")))
    r = ls(rows)
    assert r["24h"].status is S.INSUFFICIENT_HISTORY and r["4h"].status is S.OK


# ------------------------------------------------------------------ values: MISSING_VALUE vs INVALID


@pytest.mark.parametrize("which", ["start", "latest"])
def test_missing_ratio_is_missing_value_not_missing_history(which):
    rows = series(["1"] * 25)
    (rows[0] if which == "start" else rows[-1]).ratio = None
    x = ls(rows)["24h"]
    assert x.status is S.MISSING_VALUE and f"the {which} bar" in x.reason and "not missing history" in x.reason
    assert x.change is None and x.long_share is None


@pytest.mark.parametrize("bad", [D(-1), D("-0.0001"), D("NaN"), D("Infinity"), 1.5, "abc"])
def test_negative_non_finite_float_or_text_ratio_is_invalid(bad):
    rows = series(["1"] * 25)
    rows[-1].ratio = bad
    assert all(x.status is S.INVALID and x.change is None for x in ls(rows).values())


def test_invalid_beats_missing_and_the_order_is_deterministic():
    rows = series(["1"] * 25)
    rows[0].ratio = None  # start of 24h missing
    rows[-1].ratio = D(-2)  # latest invalid
    assert ls(rows)["24h"].status is S.INVALID


def test_extreme_decimals_are_invalid_and_large_valid_values_stay_exact():
    inexact = ls(series(["1"] * 24 + ["1E+2000"]))
    assert all(x.status is S.INVALID and "cannot be computed" in x.reason for x in inexact.values())
    overflow = ls(series(["1E+999998"] * 24 + ["2E+999998"]))
    assert all(x.status is S.INVALID and "Overflow" in x.reason for x in overflow.values())
    big = ls(series(["1E+30"] * 24 + ["3E+30"]))["24h"]
    assert big.change.absolute == D("2E+30") and big.change.percent == 200 and big.long_share.to_long_share == share("3E+30")


# ------------------------------------------------------------------ as_of / look-ahead


def test_bars_after_as_of_or_not_yet_available_are_never_used():
    rows = series([str(i) for i in range(25)])
    rows += [Row(AS_OF, AS_OF + H, AS_OF + H, True, D(1000)),  # ends after as_of
             Row(AS_OF, AS_OF + H, AS_OF - H, True, D(777))]  # corrupt: available_at < period_end > as_of
    x = ls(rows)["1h"]
    span(x.change, 1)
    assert x.change.to_value == D(24) and x.rejected == {"buckets_not_available": 2}
    late = series([str(i) for i in range(25)])
    late[-1].available_at = AS_OF + MS
    y = ls(late)["1h"]
    span(y.change, 1, to=AS_OF - H)
    assert y.change.to_value == D(23)


def test_moving_as_of_back_removes_later_bars():
    x = ls(series([str(i) for i in range(25)]), as_of=AS_OF - 3 * H)["1h"]
    span(x.change, 1, to=AS_OF - 3 * H)
    assert (x.change.from_value, x.change.to_value) == (D(20), D(21))


def test_aware_non_utc_as_of_is_equivalent_and_naive_is_rejected():
    rows = series(QUAD)
    assert ls(rows, as_of=AS_OF.astimezone(timezone(timedelta(hours=-5)))) == ls(rows)
    with pytest.raises(TimingError):
        ls(rows, as_of=datetime(2026, 11, 3))  # noqa: DTZ001 - naive on purpose
    with pytest.raises(TimingError):
        ls(rows, "everyone", "1H", as_of=datetime(2026, 11, 3))  # noqa: DTZ001 - rejected even when unsupported


def test_input_order_does_not_matter():
    rows = series(QUAD)
    assert ls(rows) == ls(list(reversed(rows)))


# ------------------------------------------------------------------ coverage (report only)


def test_coverage_of_a_contiguous_series():
    r = ls(series(QUAD))
    for name, expected in (("1h", 2), ("4h", 5), ("24h", 25)):
        c = r[name].coverage
        assert (c["expected"], c["present"], c["ambiguous"], c["missing"]) == (expected, expected, 0, 0)
        assert c["missing_ends"] == [] and c["fraction"] == 1 and c["bar_seconds"] == 3600
        assert c["window_end"] == AS_OF and c["window_start"] == AS_OF - (expected - 1) * H


def test_coverage_reports_interior_gaps_and_duplicates_without_changing_status():
    rows = [x for x in series(QUAD) if x.period_end not in (AS_OF - 3 * H, AS_OF - 10 * H)]
    rows.append(replace(rows[0], period_start=AS_OF - 6 * H, period_end=AS_OF - 5 * H, available_at=AS_OF - 5 * H))
    r = ls(rows)  # AS_OF-5h now appears twice (ambiguous)
    assert all(x.status is S.OK for x in r.values())  # D5: interior gaps never downgrade
    c24 = r["24h"].coverage
    assert (c24["expected"], c24["present"], c24["ambiguous"], c24["missing"]) == (25, 22, 1, 2)
    assert c24["missing_ends"] == [AS_OF - 3 * H, AS_OF - 10 * H] and c24["fraction"] == rounded(lambda: D(22) / 25)
    c4 = r["4h"].coverage
    assert (c4["expected"], c4["present"], c4["ambiguous"], c4["missing"], c4["missing_ends"]) == (5, 4, 0, 1, [AS_OF - 3 * H])
    assert r["1h"].coverage["missing"] == 0
    prov = series(QUAD)
    prov[-8].is_final = False  # an interior provisional bar is not usable: it is missing, never filled
    c = ls(prov)["24h"].coverage
    assert c["missing"] == 1 and c["missing_ends"] == [AS_OF - 7 * H]


def test_coverage_is_none_for_non_ok_results():
    r = ls(series(["1"] * 5))
    assert r["24h"].status is S.INSUFFICIENT_HISTORY and r["24h"].coverage is None


# ------------------------------------------------------------------ malformed rows and output


def test_rows_missing_attributes_raise_a_clear_value_error():
    class Bare:
        pass

    with pytest.raises(ValueError, match="bucket row Bare lacks required attribute"):
        ls([Bare()])

    @dataclass
    class NoRatio:
        period_start: datetime = AS_OF - H
        period_end: datetime = AS_OF
        available_at: datetime = AS_OF
        is_final: bool = True
        exchange: str = "okx"
        symbol: str = "X"
        scope: str = "instrument"
        metric: str = "accounts"
        source: str = "okx_rubik_ls_contract_1H"
        period_seconds: int = 3600

    with pytest.raises(ValueError, match=r"lacks required attribute\(s\) \['ratio'\]"):
        ls([NoRatio()])


def test_as_dict_carries_label_meaning_and_rejected():
    rows = series(QUAD)
    rows[-1].is_final = False
    d = ls(rows)["1h"].as_dict()
    assert d["status"] == "OK" and d["change"]["direction"] == "UP" and "not a signal" in d["meaning"]
    assert d["long_share"]["label"].startswith("calculated") and d["rejected"] == {"buckets_not_final": 1}
    assert d["coverage"]["expected"] == 2 and d["period"] == "1H"


def test_custom_horizons_and_their_validation():
    x = ls(series(QUAD), horizons={"2h": 7200})["2h"]
    span(x.change, 2)
    assert x.change.from_value == QUAD[22]
    for bad in ({}, {"x": 0}, {"x": 1.5}, {"x": True}):
        with pytest.raises(ValueError, match="horizons"):
            ls([], horizons=bad)


# ------------------------------------------------------------------ coverage: off-grid bars (audit M1)

OFF = timedelta(minutes=30)


def off_grid_bar(end, ratio="1.5"):
    """A final 1h bar of the same series ending BETWEEN grid ends (e.g. at :30)."""
    return replace(series(["1"])[0], period_start=end - H, period_end=end, available_at=end, ratio=D(ratio))


def test_off_grid_bar_without_a_missing_grid_point_does_not_inflate_coverage():
    plain = ls(series(QUAD))
    r = ls(series(QUAD) + [off_grid_bar(AS_OF - OFF)])  # audit case: an extra bar ending at -30 min
    for name, expected in (("1h", 2), ("4h", 5), ("24h", 25)):
        x = r[name]
        assert x.status is S.OK and x.change == plain[name].change and x.rejected == {}  # D5: nothing else changes
        c = x.coverage
        assert (c["expected"], c["present"], c["ambiguous"], c["missing"], c["fraction"]) == (expected, expected, 0, 0, 1)
        assert (c["off_grid"], c["off_grid_ends"], c["missing_ends"]) == (1, [AS_OF - OFF], [])
    assert (plain["24h"].coverage["off_grid"], plain["24h"].coverage["off_grid_ends"]) == (0, [])


def test_off_grid_bar_never_fills_a_missing_grid_point():
    hole = [x for x in series(QUAD) if x.period_end != AS_OF - 2 * H]
    c = ls(hole + [off_grid_bar(AS_OF - OFF)])["4h"].coverage  # audit case: hole at -2h + off-grid bar at -30 min
    assert (c["expected"], c["present"], c["missing"], c["missing_ends"]) == (5, 4, 1, [AS_OF - 2 * H])
    assert (c["off_grid"], c["off_grid_ends"], c["fraction"]) == (1, [AS_OF - OFF], D("0.8"))
    near = ls(hole + [off_grid_bar(AS_OF - 2 * H + OFF)])["4h"].coverage  # right next to the hole: still no fill
    assert (near["present"], near["missing"], near["missing_ends"], near["fraction"]) == (4, 1, [AS_OF - 2 * H], D("0.8"))
    assert near["off_grid_ends"] == [AS_OF - 2 * H + OFF]
    assert ls(hole)["4h"].coverage["present"] == near["present"]  # the off-grid bar adds nothing to present


def test_off_grid_duplicates_are_reported_once_and_keep_duplicate_semantics():
    end = AS_OF - 5 * H - OFF
    x = ls(series(QUAD) + [off_grid_bar(end, "2"), off_grid_bar(end, "3")])["24h"]
    c = x.coverage
    assert x.status is S.OK and x.rejected == {"buckets_duplicate": 2}  # still ambiguous, never used
    assert (c["present"], c["ambiguous"], c["missing"], c["off_grid"], c["off_grid_ends"]) == (25, 0, 0, 1, [end])
    on_grid = ls(series(QUAD) + [replace(series(QUAD)[10], ratio=D(9))])["24h"].coverage  # duplicate at -14h
    assert (on_grid["present"], on_grid["ambiguous"], on_grid["missing"], on_grid["off_grid"]) == (24, 1, 0, 0)


def test_off_grid_listing_is_newest_first_and_capped_while_the_count_is_complete():
    noise = [off_grid_bar(AS_OF - k * H - OFF) for k in range(12)]  # 12 off-grid ends inside 24h
    c = ls(series(QUAD) + noise)["24h"].coverage
    assert c["off_grid"] == 12 and c["off_grid_ends"] == [AS_OF - k * H - OFF for k in range(10)]
    assert (c["present"], c["missing"], c["fraction"]) == (25, 0, 1)


def test_coverage_stays_bounded_and_order_independent_under_random_off_grid_noise():
    rng = random.Random(7_502)
    checked = 0
    for _ in range(300):
        rows = [x for x in series(QUAD) if x.period_end in (AS_OF, AS_OF - 24 * H) or rng.random() < 0.7]
        rows += [off_grid_bar(AS_OF - timedelta(minutes=rng.randint(1, 24 * 60 - 1)), str(rng.randint(0, 9)))
                 for _ in range(rng.randint(0, 6))]
        if rng.random() < 0.3:
            rows.append(replace(rng.choice(rows), ratio=D(42)))
        shuffled = rows[:]
        rng.shuffle(shuffled)
        r = ls(rows)
        assert r == ls(shuffled)
        for x in r.values():
            if x.status is not S.OK:
                continue
            checked += 1
            c = x.coverage
            grid = {c["window_end"] - H * k for k in range(c["expected"])}
            assert 0 <= c["fraction"] <= 1 and c["missing"] >= 0 and c["off_grid"] >= 0
            assert c["present"] + c["ambiguous"] + c["missing"] == c["expected"]
            assert c["fraction"] == rounded(lambda c=c: D(c["present"]) / c["expected"])
            assert not set(c["off_grid_ends"]) & grid and set(c["missing_ends"]) <= grid
    assert checked > 200


def test_missing_listing_is_newest_first_and_capped_while_the_count_is_complete():  # audit L3
    rows = [x for x in series(QUAD) if not AS_OF - 13 * H <= x.period_end <= AS_OF - 2 * H]  # 12 grid ends missing
    x = ls(rows)["24h"]
    c = x.coverage
    assert x.status is S.OK and (c["expected"], c["present"], c["missing"]) == (25, 13, 12)
    assert c["missing_ends"] == [AS_OF - k * H for k in range(2, 12)]
