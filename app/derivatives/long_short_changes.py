"""Stage 7.5-B.2: long/short ratio change over matching horizons for ONE series. Pure: no I/O.

Input: the stored rows of ONE long/short series (dataset + instrument/currency + period), already read
point-in-time by the caller (``DerivativesRepository``); this module never reads storage, the network or the
clock. A series is identified by (exchange, symbol, scope, metric, source, period_seconds); rows that differ
in any of them, or that do not belong to the requested ``dataset`` / ``period``, raise ValueError - two
series are never mixed (e.g. OKX 1D (UTC+8) and 1Dutc, or account and position ratios).

Method (per horizon in ``alignment.HORIZONS``: 1h, 4h, 24h), shared with the OI analytics
(``horizon_change.BarSeries``):
* a bar counts only if final, exactly one period long, ``available_at <= as_of`` and ``period_end <= as_of``
  (``alignment.select_buckets``); the provisional newest bar is never used (it is counted in ``rejected``);
* LATEST = the newest usable bar (by ``period_end``), fresh per ``max_age_seconds`` (required, at least one
  bar; recommended as in ``long_short_view``: the long/short freshness setting + one bar + finality grace);
* START = the bar ending exactly one horizon earlier; a horizon must be a whole number of bars. Nothing is
  interpolated, forward-filled or replaced by a neighbouring bar;
* ratio change: absolute = exact; percent = absolute x 100 / |start| (50 digits), None for a zero start;
  direction = the sign of the exact absolute change;
* CALCULATED shares (``long_short_analytics.shares``, labelled, never replacing the ratio):
  long_share = r / (1 + r), short_share = 1 / (1 + r) for every finite r >= 0 (r = 0 gives exactly 0 and
  1); the long-share change = to - from (exact difference of the two 50-digit shares), percentage points =
  change x 100. For account datasets these are shares of ACCOUNTS, for top_positions of POSITION SIZE.

Statuses (``horizon_change.ChangeStatus``), first failing check wins: UNSUPPORTED (unknown dataset, a period
the dataset does not offer, or a horizon that is not a whole number of bars), NO_DATA, INVALID (ambiguous
latest), STALE, INSUFFICIENT_HISTORY (no bar ending exactly one horizon earlier), INVALID (ambiguous start),
INVALID (a ratio that is negative, NaN / infinite, a float or not a number, at either end - a Decimal, an int or
numeric text is accepted, as ``units.parse_decimal``), MISSING_VALUE (a bar without a ratio), INVALID (a change
that cannot be computed). A non-OK result carries no numbers.

``coverage`` (OK results only, report-only: it never changes the status) of the bar GRID latest, latest - bar,
..., start (horizon / bar + 1 grid ends = expected): present = grid ends with one usable bar; ambiguous = grid
ends with duplicated bars; missing = expected - present - ambiguous (>= 0); missing_ends = the first 10 missing
grid ends counted back from latest; fraction = present / expected (50 digits, within 0..1). A usable or
duplicated bar ending BETWEEN grid points is counted in off_grid / off_grid_ends (the first 10 distinct ends, newest first)
and never fills a grid point; no timestamp is rounded or shifted onto the grid. Nothing is filled.

Not a signal: a ratio above 1 is not bullish, below 1 not bearish, and a change does not prove a capital flow.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.derivatives.alignment import _require
from app.derivatives.horizon_change import (
    BarSeries,
    ChangeStatus,
    Fail,
    ValueChange,
    check_horizons,
    check_max_age,
    value_change,
)
from app.derivatives.long_short import DATASETS, dataset_periods, series_source
from app.derivatives.long_short_analytics import SHARE_OF, shares
from app.derivatives.units import UnitError, exact, parse_decimal, rounded

IDENTITY_FIELDS = ("exchange", "symbol", "scope", "metric", "source", "period_seconds")
_ROW_ATTRS = ("period_start", "period_end", "available_at", "is_final", *IDENTITY_FIELDS, "ratio")
MAX_LISTED = 10
SHARE_LABEL = ("calculated from the ratio: long_share = r / (1 + r), short_share = 1 / (1 + r); not stored, "
               "not a replacement for the ratio")
MEANING = ("Describes the exchange's published long/short ratio and its change over the horizon. A ratio above or "
           "below 1 is not bullish or bearish, a change does not prove a capital flow, and this is not a signal "
           "or a forecast.")


@dataclass(frozen=True, slots=True)
class ShareChange:
    """Calculated shares at both ends and the long-share change (see the module docstring)."""

    share_of: str
    from_long_share: Decimal
    to_long_share: Decimal
    from_short_share: Decimal
    to_short_share: Decimal
    change: Decimal  # to_long_share - from_long_share (a fraction of 1)
    percentage_points: Decimal  # change x 100

    def as_dict(self) -> dict[str, Any]:
        return {"share_of": self.share_of, "from_long_share": self.from_long_share,
                "to_long_share": self.to_long_share, "from_short_share": self.from_short_share,
                "to_short_share": self.to_short_share, "change": self.change,
                "percentage_points": self.percentage_points, "label": SHARE_LABEL}


@dataclass(frozen=True, slots=True)
class LSChange:
    horizon: str
    status: ChangeStatus
    reason: str | None = None
    dataset: str | None = None
    period: str | None = None
    period_seconds: int | None = None
    change: ValueChange | None = None  # of the ratio
    long_share: ShareChange | None = None
    coverage: dict[str, Any] | None = None
    rejected: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"horizon": self.horizon, "status": self.status.value, "reason": self.reason, "dataset": self.dataset,
                "period": self.period, "period_seconds": self.period_seconds,
                "change": self.change.as_dict() if self.change else None,
                "long_share": self.long_share.as_dict() if self.long_share else None,
                "coverage": dict(self.coverage) if self.coverage is not None else None,
                "rejected": dict(self.rejected), "meaning": MEANING}


class _LSSeries(BarSeries):
    label = "long/short"


def _identity(rows: Sequence[Any], expected: dict[str, Any]) -> None:
    """One series only: every identity field has one value, equal to the requested one where it is known."""
    for name in IDENTITY_FIELDS:
        values = {getattr(r, name) for r in rows}
        if len(values) > 1:
            raise ValueError(f"mixed long/short series: {name} has several values {sorted(map(str, values))}")
        if values and name in expected and next(iter(values)) != expected[name]:
            raise ValueError(f"rows are {name}={next(iter(values))!s}, requested {expected[name]!s}: another series")


def _ratio(row: Any, where: str) -> Decimal | None:
    value = row.ratio
    if value is None:
        return None
    try:
        r = parse_decimal(value, "ratio")
    except UnitError as exc:
        raise Fail(ChangeStatus.INVALID, f"the {where} ratio is rejected: {exc}") from None
    if r < 0:
        raise Fail(ChangeStatus.INVALID, f"the {where} ratio is negative ({r}): a long/short ratio cannot be")
    return r


def _share_change(dataset: str, old: Decimal, new: Decimal) -> ShareChange:
    try:
        a, b = shares(old), shares(new)
        change = exact(lambda: b["long_share"] - a["long_share"], "long-share change")
        points = exact(lambda: change * 100, "percentage points")
    except (UnitError, ArithmeticError, TypeError) as exc:
        raise Fail(ChangeStatus.INVALID, f"long/short shares cannot be computed ({type(exc).__name__})") from None
    return ShareChange(SHARE_OF[dataset], a["long_share"], b["long_share"], a["short_share"], b["short_share"],
                       change, points)


def _coverage(series: _LSSeries, start: datetime, latest: datetime, horizon_seconds: int) -> dict[str, Any]:
    """Coverage of the bar grid latest, latest - bar, ..., start: only a bar ending exactly ON a grid point counts;
    bars ending between grid points are reported as off-grid and never fill a grid point (nothing is shifted)."""
    bar = series.bar
    expected = horizon_seconds // int(bar.total_seconds()) + 1
    grid = [latest - bar * k for k in range(expected)]  # newest first; grid[-1] == start
    on_grid = set(grid)
    present = sum(1 for t in grid if t in series.by_end)
    ambiguous = sum(1 for t in grid if t in series.ambiguous)
    missing = [t for t in grid if t not in series.by_end and t not in series.ambiguous]
    off_grid = sorted((t for t in (*series.by_end, *series.ambiguous) if start <= t <= latest and t not in on_grid),
                      reverse=True)
    return {"window_start": start, "window_end": latest, "bar_seconds": int(bar.total_seconds()),
            "expected": expected, "present": present, "ambiguous": ambiguous, "missing": len(missing),
            "missing_ends": missing[:MAX_LISTED], "off_grid": len(off_grid), "off_grid_ends": off_grid[:MAX_LISTED],
            "fraction": rounded(lambda: Decimal(present) / expected)}


def long_short_changes(rows: Sequence[Any], dataset: str, period: str, *, as_of: datetime, max_age_seconds: float,
                       horizons: Mapping[str, int] | None = None) -> dict[str, LSChange]:
    """Ratio change over each horizon for ONE long/short series, as known at ``as_of``."""
    check_max_age(max_age_seconds)
    chosen = check_horizons(horizons)
    for r in rows:
        _require(r, _ROW_ATTRS, "bucket")
    spec = DATASETS.get(dataset) if isinstance(dataset, str) else None
    seconds = dataset_periods(dataset).get(period) if spec is not None else None
    expected: dict[str, Any] = {}
    refusal = None
    if spec is None:
        refusal = Fail(ChangeStatus.UNSUPPORTED, f"unknown long/short dataset {dataset!r}; supported: {list(DATASETS)}")
    else:
        expected.update(scope=spec.scope.value, metric=spec.metric.value)
        if seconds is None:
            refusal = Fail(ChangeStatus.UNSUPPORTED, f"{period!r} is not offered for {dataset}; supported: "
                                                     f"{list(dataset_periods(dataset))}")
        else:
            expected.update(source=series_source(dataset, period), period_seconds=seconds)
    _identity(rows, expected)
    series = _LSSeries(rows, None if seconds is None else timedelta(seconds=seconds), refusal, as_of, max_age_seconds)
    meta = {"dataset": dataset, "period": period, "period_seconds": seconds}
    out: dict[str, LSChange] = {}
    for name, horizon_seconds in chosen.items():
        try:
            latest = series.gate(horizon_seconds)
            start = series.start_for(latest, horizon_seconds)
            old, new = _ratio(series.by_end[start], "start"), _ratio(series.by_end[latest], "latest")
            if old is None or new is None:
                where, when = ("start", start) if old is None else ("latest", latest)
                raise Fail(ChangeStatus.MISSING_VALUE, f"the {where} bar ending {when.isoformat()} exists but has no "
                                                       "ratio (a missing value, not missing history)")
            change = value_change(start, latest, old, new, "long/short ratio")
            share = _share_change(dataset, old, new)
        except Fail as fail:
            out[name] = LSChange(name, fail.status, fail.reason, **meta, rejected=dict(series.rejected))
            continue
        out[name] = LSChange(name, ChangeStatus.OK, None, **meta, change=change, long_share=share,
                             coverage=_coverage(series, start, latest, horizon_seconds), rejected=dict(series.rejected))
    return out
