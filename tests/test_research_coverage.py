"""Stage 13.5: deriving 4H open interest from 1H observations (stock semantics, alignment, missing data, point in
time) and the coverage / quality report (gaps, provisional rows, grid, OHLC, outliers, derivatives series)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from app.research.coverage import (
    candle_coverage,
    report,
    series_coverage,
    summary_table,
)
from app.research.oi_aggregation import consistency, derive_4h, is_4h_boundary

T = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)  # a 4H boundary
H = timedelta(hours=1)


@dataclass
class OI:
    period_start: datetime
    period_end: datetime
    available_at: datetime
    is_final: bool
    oi_contracts: D | None
    oi_coin: D | None
    oi_usd: D | None


def hourly(n=12, *, start=T, value=lambda i: 1000 + i, delay=timedelta(minutes=5), skip=(), provisional=()):
    rows = []
    for i in range(n):
        if i in skip:
            continue
        s = start + H * i
        v = D(value(i))
        rows.append(OI(s, s + H, s + H + delay, i not in provisional, v * 100, v, v * 60000))
    return rows


# ------------------------------------------------------------------ 4H derivation


def test_the_4h_value_is_the_last_hourly_observation_not_a_sum():
    out = derive_4h(hourly(12), as_of=T + 12 * H + timedelta(minutes=10), start=T, end=T + 12 * H)
    bars = out["bars"]
    assert [b.period_end for b in bars] == [T + 4 * H, T + 8 * H, T + 12 * H]
    assert [b.values["oi_coin"] for b in bars] == [D(1003), D(1007), D(1011)]  # the hour ENDING at the boundary
    assert bars[0].values["oi_coin"] != sum(D(1000 + i) for i in range(4))  # never 4 hours added up
    assert bars[0].period_start == T and bars[0].source_slot == T + 3 * H and bars[0].hourly_observations == 4
    assert bars[0].available_at == T + 4 * H + timedelta(minutes=5)  # the source observation's availability


def test_a_missing_boundary_observation_stays_missing():
    out = derive_4h(hourly(12, skip=(7,)), as_of=T + 13 * H, start=T, end=T + 12 * H)
    assert [b.period_end for b in out["bars"]] == [T + 4 * H, T + 12 * H]
    assert out["missing"] == [{"period_end": T + 8 * H, "hourly_observations": 3}]
    # a gap INSIDE the window does not matter for a stock, it is only counted
    inner = derive_4h(hourly(12, skip=(5,)), as_of=T + 13 * H, start=T, end=T + 12 * H)
    assert len(inner["bars"]) == 3 and inner["bars"][1].hourly_observations == 3


def test_point_in_time_and_incomplete_windows():
    rows = hourly(12)
    at = T + 8 * H + timedelta(minutes=2)  # the 07:00-08:00 bar ended but is not available until 08:05
    out = derive_4h(rows, as_of=at, start=T, end=T + 12 * H)
    assert [b.period_end for b in out["bars"]] == [T + 4 * H]
    assert out["missing"] == [{"period_end": T + 8 * H, "hourly_observations": 3}]
    assert out["incomplete"] == [T + 12 * H]  # the window has not ended at as_of: never derived
    provisional = derive_4h(hourly(12, provisional=(3,)), as_of=T + 13 * H, start=T, end=T + 12 * H)
    assert provisional["missing"][0]["period_end"] == T + 4 * H  # a provisional bar is not used


def test_boundaries_and_window_edges():
    assert is_4h_boundary(T) and is_4h_boundary(T + 4 * H) and not is_4h_boundary(T + 2 * H)
    assert not is_4h_boundary(T + timedelta(minutes=1))
    out = derive_4h(hourly(12), as_of=T + 13 * H, start=T + 4 * H, end=T + 8 * H)
    assert [b.period_end for b in out["bars"]] == [T + 8 * H]  # (start, end]: the start boundary is excluded
    odd = derive_4h(hourly(12), as_of=T + 13 * H, start=T + H, end=T + 9 * H)
    assert [b.period_end for b in odd["bars"]] == [T + 4 * H, T + 8 * H]
    wrong_length = [OI(T + 2 * H, T + 4 * H, T + 4 * H, True, D(1), D(1), D(1))]  # 2 h ending ON a boundary
    out = derive_4h(wrong_length, as_of=T + 5 * H, start=T, end=T + 4 * H)
    assert out["bars"] == [] and out["missing"][0]["period_end"] == T + 4 * H


def test_consistency_with_the_native_series():
    hours = hourly(12)
    derived = derive_4h(hours, as_of=T + 13 * H, start=T, end=T + 12 * H)["bars"]
    native = [OI(T + 4 * H * k - 4 * H, T + 4 * H * k, T + 4 * H * k + timedelta(minutes=5), True,
                 D(1000 + 4 * k - 1) * 100, D(1000 + 4 * k - 1), D(1000 + 4 * k - 1) * 60000) for k in (1, 2, 3)]
    ok = consistency(derived, native, as_of=T + 13 * H)
    assert (ok["compared"], ok["exact_matches"], ok["mismatch_count"]) == (3, 3, 0)
    assert ok["verdict"] == "derived = native at every compared boundary"
    native[1] = OI(native[1].period_start, native[1].period_end, native[1].available_at, True,
                   D(100700), D("1007.5"), D(1007) * 60000)
    bad = consistency(derived, native[:2], as_of=T + 13 * H)
    assert bad["mismatch_count"] == 1 and bad["only_derived"] == 1 and "do not substitute" in bad["verdict"]
    assert bad["mismatches"][0]["differences"]["oi_coin"]["relative"] == D("0.5") / D("1007.5")
    tiny = list(native)
    tiny[1] = OI(native[1].period_start, native[1].period_end, native[1].available_at, True,
                 D(100700), D("1007.000000001"), D(1007) * 60000)
    assert consistency(derived, tiny, as_of=T + 13 * H)["mismatch_count"] == 1  # exact: no tolerance


# ------------------------------------------------------------------ coverage


@dataclass
class C:
    open_time: datetime
    open: D
    high: D
    low: D
    close: D
    volume: D
    is_final: bool = True
    source: str = "okx_rest"
    ingested_at: datetime = T


def candles(n, *, start=T, step=timedelta(minutes=15), skip=(), spike=None, **kw):
    out = []
    for i in range(n):
        if i in skip:
            continue
        c = D(100) + D(i % 5) / 10
        if spike is not None and i == spike:
            c = D(200)
        out.append(C(start + step * i, c, c + D("0.2"), c - D("0.2"), c, D(10), **kw))
    return out


def test_candle_coverage_counts_gaps_and_quality():
    rows = candles(100, skip=(10, 11, 12, 50))
    cov = candle_coverage(rows, "15m", now=T + timedelta(minutes=15 * 101))
    assert (cov["bars"], cov["expected_bars"], cov["missing_bars"], cov["gap_ranges"]) == (96, 100, 4, 2)
    assert cov["gap_percent"] == 4.0 and cov["largest_gap"]["bars"] == 3
    assert cov["first"] == T and cov["last"] == T + timedelta(minutes=15 * 99) and cov["strictly_increasing"]
    assert cov["duplicates"] == 0 and cov["sources"] == {"okx_rest": 96}
    assert any("4.00 % of bars missing" in w for w in cov["warnings"])


def test_candle_quality_warnings():
    rows = candles(60, spike=30)
    rows[5] = C(rows[5].open_time, D(100), D(99), D(98), D(100), D(0))  # high below the close; zero volume
    rows.append(C(T + timedelta(minutes=15 * 60, seconds=7), D(100), D(101), D(99), D(100), D(1), is_final=False))
    cov = candle_coverage(rows, "15m", now=T + timedelta(days=5))
    assert cov["inconsistent_ohlc_bars"] == 1 and cov["zero_volume_bars"] == 1 and cov["provisional_bars"] == 1
    assert cov["off_grid_timestamps"] == 1 and cov["return_outlier_count"] >= 2  # the spike up and back
    assert cov["return_outliers"][0]["time"] in (T + timedelta(minutes=15 * 30), T + timedelta(minutes=15 * 31))
    assert any("not current" in w for w in cov["warnings"])
    assert candle_coverage([], "1h", now=T)["warnings"] == ["no data stored"]


@dataclass
class S:
    period_end: datetime
    available_at: datetime
    is_final: bool = True


def test_series_coverage():
    rows = [S(T + H * i, T + H * i + timedelta(minutes=10)) for i in range(10) if i != 4]
    cov = series_coverage(rows, time_attr="period_end", step=H, now=T + 12 * H, lag_from="period_end")
    assert (cov["rows"], cov["expected_rows"], cov["missing_rows"]) == (9, 10, 1)
    assert cov["publication_lag_seconds"] == {"median": 600.0, "max": 600.0}
    assert series_coverage([], time_attr="period_end", step=H, now=T)["warnings"] == ["no data stored"]


def test_the_report_on_stored_data(engine):
    from tests.signals_helpers import (
        AS_OF,
        RISING_OI,
        SYM,
        seed_candles,
        seed_open_interest,
    )

    seed_candles(engine, 6.0, intraday=True)
    seed_open_interest(engine, RISING_OI)
    rep = report(engine, symbols=[SYM], now=AS_OF + timedelta(minutes=5))
    by = {c["timeframe"]: c for c in rep["candles"]}
    assert set(by) == {"5m", "15m", "1h", "4h", "1d"} and by["1h"]["bars"] == 900 and by["1h"]["missing_bars"] == 0
    oi = [d for d in rep["derivatives"] if d["dataset"] == "open_interest"]
    assert oi and oi[0]["rows"] == 30 and oi[0]["missing_rows"] == 0 and oi[0]["period_seconds"] == 3600
    funding = next(d for d in rep["derivatives"] if d["dataset"] == "funding")
    assert funding["rows"] == 0 and funding["warnings"] == ["no data stored"]
    assert rep["timezone"] == "UTC" and any(r["dataset"] == "candles" for r in summary_table(rep))
