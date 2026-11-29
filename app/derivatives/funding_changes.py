"""Stage 7.5-B.2: funding-rate level and change over matching horizons for ONE series. Pure: no I/O.

Input: the stored funding rows of ONE instrument and ONE kind, already read point-in-time by the caller
(``DerivativesRepository``, required filter ``kind``); this module never reads storage, the network or the
clock. Rows of another exchange, instrument or kind raise ValueError: settled rates and estimates are
different measurements and are never mixed. Funding rows are POINT records (no bars), so the bar machinery
is not used; the rules below are exact, never interpolated, averaged or forward-filled.

kind = "settled" (value: ``realized_rate`` only - the rate actually applied; never ``rate`` as a fallback)
* a settlement is usable from ``max(funding_time, event_time, available_at)`` (= funding_time + the finality
  grace, as stored by the collector), if final;
* LATEST = the newest usable settlement; START = the settlement at EXACTLY ``latest - horizon``; the horizon
  must be a whole number of the latest funding interval (8 h funding: 1h and 4h are UNSUPPORTED, there is no
  value between settlements); an unknown latest interval skips that rule and the exact lookup decides;
* fresh while age (as_of - funding_time) <= ``max_age_seconds`` + the latest interval (as ``funding_view``:
  a settled rate is current until the next settlement; unknown interval: no allowance).

kind = "estimate" (value: ``rate``, the exchange's predicted rate for ``funding_time``)
* usable from ``max(event_time, available_at)``; LATEST = the newest usable observation (by event_time),
  fresh while age <= ``max_age_seconds``;
* the latest estimate must still predict a FUTURE settlement: if its funding_time is at or before as_of, the
  settlement it predicts has passed and it is no current estimate -> STALE (reason says so; to_funding_time is
  kept); a funding_time before its own observation is INVALID. The start estimate may be for a past settlement;
* bounded as-of lookback: target = latest.event_time - horizon; START = the newest observation with
  event_time <= target (never a later one) and target - event_time <= ``tolerance_seconds``; otherwise
  INSUFFICIENT_HISTORY. ``tolerance_seconds`` is REQUIRED (no default: the collector runs on demand, so the
  repository has no sampling cadence to derive one from), finite, >= 0 and below the smallest horizon;
  recommended: ``derivatives_freshness_funding_seconds`` (1800 s), the repository's own limit for a current
  estimate. Exposed: target_time, elapsed_seconds = to - from, lag_seconds = target - from (0..tolerance);
* both settlement targets are exposed (from/to_funding_time). SAME_SETTLEMENT: one forecast revised.
  DIFFERENT_SETTLEMENT: predictions for different periods - absolute and basis points are given (same basis
  only) with a ``caveat``; the percent change is always None.

Basis (both kinds): values are compared only on one basis.
* both intervals known and equal -> "raw": the rates as published (exact);
* both known and different -> "8h_equivalent" for BOTH ends: rate x 28800 / interval (simple scaling, not
  compounding), exact when representable, else rounded to 50 digits and listed in ``rounded_endpoints``;
* an unknown interval at either end -> MISSING_VALUE, no numbers (raw and normalised values are never mixed).
Change on that basis: absolute = exact; basis_points = absolute x 10000 (exact); direction = sign of absolute;
percent = absolute x 100 / |from| (50 digits) ONLY when both values have the same strict sign and from != 0
(and, for estimates, the same settlement); otherwise None with ``percent_reason``. No annualisation.

Level (``latest``, OK results): the latest value, its interval, its 8h equivalent (None if the interval is
unknown) and its sign (POSITIVE / NEGATIVE / ZERO). The payment convention is given only as a labelled
general reference (``PAYMENT_CONVENTION_REFERENCE``), never as a guarantee for an instrument.

Statuses (``horizon_change.ChangeStatus``), first failing check wins: UNSUPPORTED (unknown kind); NO_DATA;
INVALID (ambiguous latest); settled only: INVALID (bad latest interval), UNSUPPORTED (horizon not a whole
number of the latest interval); STALE (age); estimate only: INVALID (the latest estimate targets a funding_time
before it was observed), STALE (the latest estimate's funding_time is at or before as_of); INSUFFICIENT_HISTORY
(no settlement at exactly latest - horizon / no estimate within the tolerance); INVALID (ambiguous start);
INVALID (a rate that is a float, NaN / infinite or not a number - a Decimal, an int or numeric text is accepted,
as ``units.parse_decimal`` -, an interval that is not a positive integer, an estimate observed after its own
funding_time - at either end);
MISSING_VALUE (no realized_rate / rate, then no interval); INVALID (a value that cannot be computed, e.g.
extreme Decimals). A non-OK result carries no numbers.

``coverage`` (OK results only, report-only, never changes the status), window [start, latest]:
* settled: the window interval I = the one known interval of every usable settlement after the start (the
  start's own interval describes the period before the window). I is inferred from the STORED rows only: a
  settlement missing from storage contributes no interval, so a schedule change inside a gap is not seen and
  the grid of I may expect more or fewer points than the true schedule had (fraction = 1 still requires every
  grid point to be stored). With one I dividing the window, coverage is
  of the GRID latest, latest - I, ..., start (expected = span / I + 1 points): present = grid points with one
  usable settlement, ambiguous = grid points with duplicated ones, missing = expected - present - ambiguous
  (>= 0), missing_times (first 10, counted back from latest), fraction = present / expected (within 0..1),
  gaps = consecutive present grid points more than I apart; settlements BETWEEN grid points are counted in
  off_grid / off_grid_times (the first 10, newest first) and never fill a grid point (nothing is shifted). Otherwise present /
  ambiguous count every usable / duplicated settlement in the window and expected, missing, missing_times,
  off_grid, off_grid_times, fraction and gaps are None with a reason;
* estimate: observations, ambiguous, max_gap_seconds (consecutive present observations, endpoints included);
  expected / missing / fraction are None - there is no sampling cadence to expect.

Rows that are provisional or not yet usable at as_of are never used; they are counted in ``rejected``
(points_not_final / points_not_available), duplicates in points_duplicate.

Not a signal: a funding level or change describes what the exchange published and says nothing about what
happens next.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from typing import Any

from app.derivatives.alignment import _require
from app.derivatives.freshness import FreshnessStatus, assess
from app.derivatives.funding_analytics import EIGHT_HOURS
from app.derivatives.horizon_change import (
    ChangeStatus,
    Fail,
    ValueChange,
    check_horizons,
    check_max_age,
    value_change,
)
from app.derivatives.models import FundingKind, as_utc
from app.derivatives.units import (
    PeriodRate,
    UnitError,
    exact,
    fraction,
    parse_decimal,
    rounded,
)

KINDS = tuple(k.value for k in FundingKind)  # ("settled", "estimate")
VALUE_FIELD = {FundingKind.SETTLED.value: "realized_rate", FundingKind.ESTIMATE.value: "rate"}
# One funding series = (exchange, symbol, kind). ``source`` is deliberately NOT an identity field: it is provenance
# (which endpoint delivered the row), not a different measurement. The natural key / unique constraint is
# (exchange, symbol, kind, funding_time, slot_time) without source (schemas.DATASETS["funding"]), the repository
# treats a re-delivery of the same fact from another source as the same row (repository._IGNORED_FOR_CONFLICT) and
# requires only ``kind`` to read a series; rejecting mixed sources would reject valid repository reads. (For
# long/short, source names the bar alignment and IS identity.) period_seconds does not apply: funding rows are
# point records (period_seconds = 0).
IDENTITY_FIELDS = ("exchange", "symbol", "kind")
_ROW_ATTRS = ("funding_time", "event_time", "available_at", "is_final", "interval_seconds", *IDENTITY_FIELDS)
REJECTED_COUNTERS = ("points_not_final", "points_not_available", "points_duplicate")
MAX_LISTED = 10
MEANING = ("Describes funding rates as published by the exchange and their change over the horizon. Not a "
           "signal, a forecast or a recommendation: a funding level says nothing about what happens next.")
PAYMENT_CONVENTION_REFERENCE = (
    "General reference only, not a guarantee for any specific instrument or time: on perpetual swaps a positive "
    "funding rate usually means long positions pay short positions at settlement, and a negative rate the "
    "reverse. The instrument's own exchange rules decide.")
DIFFERENT_SETTLEMENT_CAVEAT = (
    "The two estimates predict DIFFERENT settlements (see from_funding_time / to_funding_time): the difference "
    "compares predictions for different periods and is not a revision of one forecast.")


class Sign(StrEnum):
    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    ZERO = "ZERO"


class Basis(StrEnum):
    RAW = "raw"
    EIGHT_HOUR_EQUIVALENT = "8h_equivalent"


class TargetRelation(StrEnum):
    SAME_SETTLEMENT = "SAME_SETTLEMENT"
    DIFFERENT_SETTLEMENT = "DIFFERENT_SETTLEMENT"


def sign(value: Decimal) -> Sign:
    return Sign.POSITIVE if value > 0 else Sign.NEGATIVE if value < 0 else Sign.ZERO


@dataclass(frozen=True, slots=True)
class FundingLevel:
    """The latest usable value of the series (OK results only)."""

    time: datetime  # funding_time (settled) or observation event_time (estimate)
    funding_time: datetime
    event_time: datetime
    available_at: datetime
    value_field: str
    rate: Decimal  # fraction per funding interval, as published (not percent)
    interval_seconds: int | None
    rate_8h_equivalent: Decimal | None  # simple scaling, not compounding; None if the interval is unknown
    rate_8h_equivalent_rounded: bool | None
    sign: Sign
    age_seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {"time": self.time, "funding_time": self.funding_time, "event_time": self.event_time,
                "available_at": self.available_at, "value_field": self.value_field, "rate": self.rate,
                "interval_seconds": self.interval_seconds, "rate_8h_equivalent": self.rate_8h_equivalent,
                "rate_8h_equivalent_rounded": self.rate_8h_equivalent_rounded, "sign": self.sign.value,
                "age_seconds": self.age_seconds}


@dataclass(frozen=True, slots=True)
class FundingChange:
    horizon: str
    status: ChangeStatus
    reason: str | None = None
    kind: str | None = None
    value_field: str | None = None
    latest: FundingLevel | None = None
    change: ValueChange | None = None  # on ``basis`` values
    basis: Basis | None = None
    basis_points: Decimal | None = None  # change.absolute x 10000, same basis
    percent_reason: str | None = None  # why change.percent is None
    from_rate: Decimal | None = None  # raw values as published
    to_rate: Decimal | None = None
    from_interval_seconds: int | None = None
    to_interval_seconds: int | None = None
    from_sign: Sign | None = None
    to_sign: Sign | None = None
    rounded_endpoints: tuple[str, ...] = ()  # 8h_equivalent ends that are rounded (50 digits), "from" / "to"
    from_funding_time: datetime | None = None
    to_funding_time: datetime | None = None
    target_time: datetime | None = None  # latest - horizon
    elapsed_seconds: float | None = None  # to - from
    lag_seconds: float | None = None  # target - from (0 for settled)
    target_relation: TargetRelation | None = None  # estimates only
    caveat: str | None = None
    coverage: dict[str, Any] | None = None
    rejected: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"horizon": self.horizon, "status": self.status.value, "reason": self.reason, "kind": self.kind,
                "value_field": self.value_field, "latest": self.latest.as_dict() if self.latest else None,
                "change": self.change.as_dict() if self.change else None,
                "basis": self.basis.value if self.basis else None, "basis_points": self.basis_points,
                "percent_reason": self.percent_reason, "from_rate": self.from_rate, "to_rate": self.to_rate,
                "from_interval_seconds": self.from_interval_seconds, "to_interval_seconds": self.to_interval_seconds,
                "from_sign": self.from_sign.value if self.from_sign else None,
                "to_sign": self.to_sign.value if self.to_sign else None, "rounded_endpoints": list(self.rounded_endpoints),
                "from_funding_time": self.from_funding_time, "to_funding_time": self.to_funding_time,
                "target_time": self.target_time, "elapsed_seconds": self.elapsed_seconds,
                "lag_seconds": self.lag_seconds,
                "target_relation": self.target_relation.value if self.target_relation else None,
                "caveat": self.caveat, "coverage": dict(self.coverage) if self.coverage is not None else None,
                "rejected": dict(self.rejected), "meaning": MEANING,
                "payment_convention_reference": PAYMENT_CONVENTION_REFERENCE}


# ------------------------------------------------------------------ helpers


def _check_tolerance(kind: str, tolerance_seconds: float | None, chosen: dict[str, int]) -> None:
    if tolerance_seconds is not None and (
            isinstance(tolerance_seconds, bool) or not isinstance(tolerance_seconds, (int, float))
            or not math.isfinite(tolerance_seconds) or tolerance_seconds < 0):
        raise ValueError(f"tolerance_seconds must be a finite number >= 0, got {tolerance_seconds!r}")
    if kind == FundingKind.ESTIMATE.value:
        if tolerance_seconds is None:
            raise ValueError("tolerance_seconds is required for estimates (there is no default: the collector runs on "
                             "demand, so no sampling cadence exists to derive one from)")
        smallest = min(chosen.values())
        if tolerance_seconds >= smallest:
            raise ValueError(f"tolerance_seconds ({tolerance_seconds}) must be below the smallest horizon "
                             f"({smallest}s), otherwise horizons blur into each other")
    elif kind == FundingKind.SETTLED.value and tolerance_seconds is not None:
        raise ValueError("tolerance_seconds applies to estimates only: settled funding is matched exactly")


def _identity(rows: Sequence[Any], expected: dict[str, Any]) -> None:
    for name in IDENTITY_FIELDS:
        values = {getattr(r, name) for r in rows}
        if len(values) > 1:
            raise ValueError(f"mixed funding series: {name} has several values {sorted(map(str, values))}")
        if values and name in expected and next(iter(values)) != expected[name]:
            raise ValueError(f"rows are {name}={next(iter(values))!s}, requested {expected[name]!s}: another series")


def _interval(row: Any, where: str) -> int | None:
    value = row.interval_seconds
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise Fail(ChangeStatus.INVALID, f"the {where} interval_seconds {value!r} is not a positive whole number")
    return value


def _rate(row: Any, value_field: str, where: str) -> Decimal | None:
    value = getattr(row, value_field)
    if value is None:
        return None
    try:
        return parse_decimal(value, value_field)
    except UnitError as exc:
        raise Fail(ChangeStatus.INVALID, f"the {where} {value_field} is rejected: {exc}") from None


def _eight_hour(rate: Decimal, interval: int) -> tuple[Decimal, bool]:
    """rate x 28800 / interval: exact when representable, else 50 digits (PeriodRate.rescaled), flagged."""
    try:
        return exact(lambda: rate * EIGHT_HOURS / interval, "8h equivalent"), False
    except UnitError:
        pass
    try:
        return PeriodRate(fraction(rate), interval).rescaled(EIGHT_HOURS).rate.value, True
    except (UnitError, ArithmeticError) as exc:
        raise Fail(ChangeStatus.INVALID, f"the 8h equivalent cannot be computed ({type(exc).__name__})") from None


class _TargetPassed(Fail):
    """STALE because the latest estimate's settlement has passed; keeps that funding_time for the result."""

    def __init__(self, funding_time: datetime, reason: str) -> None:
        super().__init__(ChangeStatus.STALE, reason)
        self.funding_time = funding_time


class _Points:
    """The usable funding rows of one series at ``as_of``, keyed by funding_time (settled) or event_time."""

    def __init__(self, rows: Sequence[Any], kind: str, as_of: datetime, refusal: Fail | None) -> None:
        self.as_of = as_utc(as_of, "as_of")
        self.kind, self.refusal = kind, refusal
        counts = dict.fromkeys(REJECTED_COUNTERS, 0)
        groups: dict[datetime, list[Any]] = {}
        self.by_key: dict[datetime, Any] = {}
        self.ambiguous: set[datetime] = set()
        if refusal is None:
            for r in rows:
                funding_time = as_utc(r.funding_time, "funding_time")
                event_time, available_at = as_utc(r.event_time, "event_time"), as_utc(r.available_at, "available_at")
                key = funding_time if kind == FundingKind.SETTLED.value else event_time
                if not r.is_final:
                    counts["points_not_final"] += 1
                elif max(key, event_time, available_at) > self.as_of:
                    counts["points_not_available"] += 1
                else:
                    groups.setdefault(key, []).append(r)
            for key, group in groups.items():
                if len(group) == 1:
                    self.by_key[key] = group[0]
                else:  # one row per instant is the key: a repeat cannot be told apart, so none is used
                    self.ambiguous.add(key)
                    counts["points_duplicate"] += len(group)
        self.rejected = {k: v for k, v in counts.items() if v}

    def explain(self, message: str) -> str:
        if not self.rejected:
            return message
        return f"{message} [rejected input rows: {', '.join(f'{k}={v}' for k, v in self.rejected.items())}]"

    def latest(self) -> datetime:
        if self.refusal is not None:
            raise self.refusal
        if not self.by_key and not self.ambiguous:
            raise Fail(ChangeStatus.NO_DATA, self.explain(f"no usable {self.kind} funding value at as_of"))
        latest = max([*self.by_key, *self.ambiguous])
        if latest in self.ambiguous:
            raise Fail(ChangeStatus.INVALID, f"several {self.kind} funding rows claim {latest.isoformat()}")
        return latest

    def check_fresh(self, latest: datetime, limit: float) -> None:
        fresh = assess(as_of=self.as_of, max_age_seconds=limit, latest_event_time=latest,
                       latest_available_at=as_utc(self.by_key[latest].available_at, "available_at"))
        if fresh.status is FreshnessStatus.STALE:
            raise Fail(ChangeStatus.STALE, self.explain(fresh.reason or "stale"))

    def check_estimate_target(self, latest: datetime) -> None:
        """The latest estimate predicts the settlement at its funding_time. A target before the observation is
        contradictory (INVALID); a target at or before as_of has passed, so the estimate is no current one (STALE)."""
        funding_time = as_utc(self.by_key[latest].funding_time, "funding_time")
        if funding_time < latest:
            raise Fail(ChangeStatus.INVALID, f"the latest estimate targets funding_time {funding_time.isoformat()}, "
                                             f"before it was observed ({latest.isoformat()})")
        if funding_time <= self.as_of:
            raise _TargetPassed(funding_time, self.explain(
                f"the latest estimate (observed {latest.isoformat()}) predicts the settlement at "
                f"{funding_time.isoformat()}, which is at or before as_of {self.as_of.isoformat()}: its target has "
                "passed, so it is not a current estimate"))

    def settled_start(self, latest: datetime, horizon_seconds: int) -> datetime:
        start = latest - timedelta(seconds=horizon_seconds)
        if start not in self.by_key and start not in self.ambiguous:
            raise Fail(ChangeStatus.INSUFFICIENT_HISTORY, self.explain(
                f"no settlement at exactly {start.isoformat()} (nothing is interpolated or carried forward)"))
        if start in self.ambiguous:
            raise Fail(ChangeStatus.INVALID, f"several settled funding rows claim the start {start.isoformat()}")
        return start

    def estimate_start(self, target: datetime, tolerance: float) -> datetime:
        earlier = [k for k in (*self.by_key, *self.ambiguous) if k <= target]  # never an observation after target
        if not earlier:
            raise Fail(ChangeStatus.INSUFFICIENT_HISTORY, self.explain(
                f"no estimate observed at or before the target {target.isoformat()}"))
        start = max(earlier)
        lag = (target - start).total_seconds()
        if lag > tolerance:
            raise Fail(ChangeStatus.INSUFFICIENT_HISTORY, self.explain(
                f"the nearest earlier estimate ({start.isoformat()}) is {lag:g}s before the target "
                f"{target.isoformat()}, beyond the tolerance of {tolerance:g}s (nothing is carried further back)"))
        if start in self.ambiguous:
            raise Fail(ChangeStatus.INVALID, f"several estimates were observed at the start {start.isoformat()}")
        return start


def _settled_coverage(points: _Points, start: datetime, latest: datetime) -> dict[str, Any]:
    usable = sorted(k for k in points.by_key if start <= k <= latest)
    after = [points.by_key[k].interval_seconds for k in usable if k > start]
    valid = all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in after)
    interval = after[0] if after and valid and len(set(after)) == 1 else None
    span = int((latest - start).total_seconds())
    out: dict[str, Any] = {"window_start": start, "window_end": latest, "interval_seconds": interval}
    if interval is None or span % interval:
        out.update(present=len(usable), ambiguous=sum(1 for k in points.ambiguous if start <= k <= latest),
                   expected=None, missing=None, missing_times=None, off_grid=None, off_grid_times=None, fraction=None,
                   gaps=None,
                   reason="the funding interval changes, is unknown or does not divide the window: no expected count")
        return out
    expected = span // interval + 1
    step = timedelta(seconds=interval)
    grid = [latest - step * k for k in range(expected)]  # newest first; grid[-1] == start
    on_grid = set(grid)
    present = sorted(t for t in grid if t in points.by_key)
    ambiguous = sum(1 for t in grid if t in points.ambiguous)
    missing = [t for t in grid if t not in points.by_key and t not in points.ambiguous]
    off_grid = sorted((k for k in (*points.by_key, *points.ambiguous) if start <= k <= latest and k not in on_grid),
                      reverse=True)
    gaps = [{"from": a, "to": b, "seconds": (b - a).total_seconds()}
            for a, b in pairwise(present) if (b - a).total_seconds() > interval]
    out.update(present=len(present), ambiguous=ambiguous, expected=expected, missing=len(missing),
               missing_times=missing[:MAX_LISTED], off_grid=len(off_grid), off_grid_times=off_grid[:MAX_LISTED],
               fraction=rounded(lambda: Decimal(len(present)) / expected), gaps=gaps, reason=None)
    return out


def _estimate_coverage(points: _Points, start: datetime, latest: datetime) -> dict[str, Any]:
    present = sorted(k for k in points.by_key if start <= k <= latest)
    return {"window_start": start, "window_end": latest, "observations": len(present),
            "ambiguous": sum(1 for k in points.ambiguous if start <= k <= latest),
            "max_gap_seconds": max((b - a).total_seconds() for a, b in pairwise(present)),
            "expected": None, "missing": None, "fraction": None,
            "reason": "estimates are collected on demand: there is no sampling cadence, so no expected count"}


# ------------------------------------------------------------------ public API


def funding_changes(rows: Sequence[Any], kind: str, *, as_of: datetime, max_age_seconds: float,
                    tolerance_seconds: float | None = None,
                    horizons: Mapping[str, int] | None = None) -> dict[str, FundingChange]:
    """Funding level and change over each horizon for ONE instrument and ONE kind, as known at ``as_of``."""
    check_max_age(max_age_seconds)
    chosen = check_horizons(horizons)
    known = isinstance(kind, str) and kind in KINDS
    kind = FundingKind(kind).value if known else kind
    _check_tolerance(kind, tolerance_seconds, chosen)
    value_field = VALUE_FIELD.get(kind) if known else None
    for r in rows:
        _require(r, (*_ROW_ATTRS, value_field) if value_field else _ROW_ATTRS, "funding")
    _identity(rows, {"kind": kind} if known else {})
    refusal = None if known else Fail(ChangeStatus.UNSUPPORTED, f"unknown funding kind {kind!r}; supported: {list(KINDS)}")
    points = _Points(rows, kind, as_of, refusal)
    settled = kind == FundingKind.SETTLED.value
    meta = {"kind": kind, "value_field": value_field}
    out: dict[str, FundingChange] = {}
    for name, horizon_seconds in chosen.items():
        try:
            latest = points.latest()
            to_row = points.by_key[latest]
            if settled:
                latest_interval = _interval(to_row, "latest")
                if latest_interval is not None and horizon_seconds % latest_interval:
                    raise Fail(ChangeStatus.UNSUPPORTED,
                               f"a {horizon_seconds}s horizon is not a whole number of the latest {latest_interval}s "
                               "funding interval: settled funding has no value between settlements")
                points.check_fresh(latest, max_age_seconds + (latest_interval or 0))
                target = latest - timedelta(seconds=horizon_seconds)
                start = points.settled_start(latest, horizon_seconds)
            else:
                points.check_fresh(latest, max_age_seconds)
                points.check_estimate_target(latest)
                target = latest - timedelta(seconds=horizon_seconds)
                start = points.estimate_start(target, tolerance_seconds)
            from_row = points.by_key[start]
            # values: INVALID at either end first, then MISSING_VALUE (value, then interval)
            r0, r1 = _rate(from_row, value_field, "start"), _rate(to_row, value_field, "latest")
            i0, i1 = _interval(from_row, "start"), _interval(to_row, "latest")
            ft0, ft1 = as_utc(from_row.funding_time, "funding_time"), as_utc(to_row.funding_time, "funding_time")
            if not settled:
                for where, ft, observed in (("start", ft0, start), ("latest", ft1, latest)):
                    if ft < observed:
                        raise Fail(ChangeStatus.INVALID, f"the {where} estimate targets funding_time {ft.isoformat()}, "
                                                         f"before it was observed ({observed.isoformat()})")
            if r0 is None or r1 is None:
                where, when = ("start", start) if r0 is None else ("latest", latest)
                raise Fail(ChangeStatus.MISSING_VALUE, f"the {where} {kind} row at {when.isoformat()} exists but has no "
                                                       f"{value_field} (a missing value, not missing history; no fallback)")
            if i0 is None or i1 is None:
                where = "start" if i0 is None else "latest"
                raise Fail(ChangeStatus.MISSING_VALUE, f"the funding interval is unknown at the {where} point: rates per "
                                                       "interval are not comparable (a missing value, no comparison)")
            rounded_ends: list[str] = []
            if i0 == i1:
                basis, b0, b1 = Basis.RAW, r0, r1
            else:
                basis = Basis.EIGHT_HOUR_EQUIVALENT
                (b0, rd0), (b1, rd1) = _eight_hour(r0, i0), _eight_hour(r1, i1)
                rounded_ends = [end for end, rd in (("from", rd0), ("to", rd1)) if rd]
            change = value_change(start, latest, b0, b1, "funding")
            try:
                points_bp = exact(lambda absolute=change.absolute: absolute * 10000, "basis points")
            except UnitError as exc:
                raise Fail(ChangeStatus.INVALID, f"funding basis points cannot be computed ({exc})") from None
            relation = caveat = None
            if not settled:
                relation = TargetRelation.SAME_SETTLEMENT if ft0 == ft1 else TargetRelation.DIFFERENT_SETTLEMENT
                caveat = DIFFERENT_SETTLEMENT_CAVEAT if relation is TargetRelation.DIFFERENT_SETTLEMENT else None
            if relation is TargetRelation.DIFFERENT_SETTLEMENT:
                percent_reason = "estimates for different settlements: no percent change (not one forecast revised)"
            elif b0 == 0:
                percent_reason = "zero base: a percent change is undefined"
            elif sign(b0) is not sign(b1):
                percent_reason = ("the two values do not have the same strict sign (a sign change or a zero end): a "
                                  "percent change would mislead")
            else:
                percent_reason = None
            if percent_reason is not None:
                change = replace(change, percent=None)
            eq, eq_rounded = _eight_hour(r1, i1)
            level = FundingLevel(latest, ft1, as_utc(to_row.event_time, "event_time"),
                                 as_utc(to_row.available_at, "available_at"), value_field, r1, i1, eq, eq_rounded,
                                 sign(r1), (points.as_of - latest).total_seconds())
            coverage = _settled_coverage(points, start, latest) if settled else _estimate_coverage(points, start, latest)
        except Fail as fail:
            passed = fail.funding_time if isinstance(fail, _TargetPassed) else None
            out[name] = FundingChange(name, fail.status, fail.reason, **meta, to_funding_time=passed,
                                      rejected=dict(points.rejected))
            continue
        out[name] = FundingChange(
            name, ChangeStatus.OK, None, **meta, latest=level, change=change, basis=basis, basis_points=points_bp,
            percent_reason=percent_reason, from_rate=r0, to_rate=r1, from_interval_seconds=i0, to_interval_seconds=i1,
            from_sign=sign(b0), to_sign=sign(b1), rounded_endpoints=tuple(rounded_ends), from_funding_time=ft0,
            to_funding_time=ft1, target_time=target, elapsed_seconds=(latest - start).total_seconds(),
            lag_seconds=(target - start).total_seconds(), target_relation=relation, caveat=caveat,
            coverage=coverage, rejected=dict(points.rejected))
    return out
