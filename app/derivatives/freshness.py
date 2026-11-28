"""Freshness and completeness of a derivatives metric, assessed at a given moment ``as_of``.

Statuses (in order of precedence):
* UNSUPPORTED - the exchange / instrument does not offer this metric;
* NO_DATA     - nothing usable known at as_of (age is None, never 0; a value is never invented);
* STALE       - the newest value is older than the metric's configured max age;
* PARTIAL     - fresh, but incomplete: coverage below the minimum or fewer items than expected;
* OK          - fresh and complete.

Age is measured from the value's ``event_time`` (market time) to ``as_of``. A value whose
``available_at`` is after ``as_of`` must never reach this function: that would be lookahead, and
it raises instead of being silently accepted.
"""

import math
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.derivatives.models import CoverageInterval, as_utc


class FreshnessStatus(StrEnum):
    OK = "OK"
    STALE = "STALE"
    PARTIAL = "PARTIAL"
    NO_DATA = "NO_DATA"
    UNSUPPORTED = "UNSUPPORTED"


class LookaheadError(ValueError):
    """A value was used before it was available."""


@dataclass(frozen=True, slots=True)
class Freshness:
    status: FreshnessStatus
    as_of: datetime
    max_age_seconds: float
    latest_event_time: datetime | None = None
    age_seconds: float | None = None  # None when there is no data (never 0)
    coverage: float | None = None  # 0..1 when the metric tracks coverage
    reason: str | None = None

    def as_dict(self) -> dict:
        return {"status": self.status.value, "as_of": self.as_of, "max_age_seconds": self.max_age_seconds,
                "latest_event_time": self.latest_event_time, "age_seconds": self.age_seconds,
                "coverage": self.coverage, "reason": self.reason}


def assess(*, as_of: datetime, max_age_seconds: float, latest_event_time: datetime | None = None,
           latest_available_at: datetime | None = None, supported: bool = True,
           coverage: float | None = None, min_coverage: float | None = None,
           expected_items: int | None = None, present_items: int | None = None) -> Freshness:
    as_of = as_utc(as_of, "as_of")
    _finite_number(max_age_seconds, "max_age_seconds")
    if max_age_seconds < 0:
        raise ValueError("max_age_seconds must be >= 0")
    for name, value in (("coverage", coverage), ("min_coverage", min_coverage)):
        if value is not None:
            _finite_number(value, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be within 0..1")
    for name, value in (("expected_items", expected_items), ("present_items", present_items)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{name} must be a non-negative integer")
    base = {"as_of": as_of, "max_age_seconds": max_age_seconds, "coverage": coverage}
    if not supported:
        return Freshness(FreshnessStatus.UNSUPPORTED, reason="metric not offered for this instrument/exchange", **base)
    if latest_event_time is None:
        return Freshness(FreshnessStatus.NO_DATA, reason="no value available at as_of", **base)
    event = as_utc(latest_event_time, "latest_event_time")
    if latest_available_at is not None and as_utc(latest_available_at, "latest_available_at") > as_of:
        raise LookaheadError("the latest value was not yet available at as_of")
    if event > as_of:
        raise LookaheadError("the latest value lies in the future of as_of")
    age = (as_of - event).total_seconds()
    full = {**base, "latest_event_time": event, "age_seconds": age}
    if age > max_age_seconds:
        return Freshness(FreshnessStatus.STALE, reason=f"newest value is {age:.0f}s old (limit {max_age_seconds:g}s)", **full)
    if min_coverage is not None and (coverage is None or coverage < min_coverage):
        got = "unknown" if coverage is None else f"{coverage:.1%}"
        return Freshness(FreshnessStatus.PARTIAL, reason=f"coverage {got} below {min_coverage:.0%}", **full)
    if expected_items is not None and (present_items is None or present_items < expected_items):
        return Freshness(FreshnessStatus.PARTIAL, reason=f"{present_items or 0} of {expected_items} items present", **full)
    return Freshness(FreshnessStatus.OK, **full)


def _finite_number(value, name: str) -> None:
    """Real, finite number (bool, NaN and +-inf rejected): an invalid threshold can never yield OK."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")


def coverage_fraction(intervals: list[CoverageInterval], start: datetime, end: datetime, as_of: datetime) -> float:
    """Share of [start, min(end, as_of)) covered by the intervals (overlaps merged).

    Each interval counts only up to its ``covered_until`` (last_seen_at while open) and never
    beyond ``as_of``: what happened after as_of is unknown at as_of.
    """
    start, end, as_of = as_utc(start, "start"), as_utc(end, "end"), as_utc(as_of, "as_of")
    stop = min(end, as_of)
    if stop <= start:
        raise ValueError("the window must end after it starts (and start before as_of)")
    spans = sorted((max(iv.started_at, start), min(iv.covered_until, stop)) for iv in intervals
                   if iv.started_at < stop and iv.covered_until > start)
    covered, cur_start, cur_end = 0.0, None, None
    for a, b in spans:
        if b <= a:
            continue
        if cur_end is None or a > cur_end:
            if cur_end is not None:
                covered += (cur_end - cur_start).total_seconds()
            cur_start, cur_end = a, b
        else:
            cur_end = max(cur_end, b)
    if cur_end is not None:
        covered += (cur_end - cur_start).total_seconds()
    return covered / (stop - start).total_seconds()


class Metric(StrEnum):
    """Each metric has its own freshness threshold (AFA_DERIVATIVES_FRESHNESS_*_SECONDS)."""

    FUNDING = "funding"
    OPEN_INTEREST = "open_interest"
    LONG_SHORT = "long_short"
    LIQUIDATIONS = "liquidations"


def max_age_seconds(settings, metric: Metric | str) -> int:
    return {
        Metric.FUNDING: settings.derivatives_freshness_funding_seconds,
        Metric.OPEN_INTEREST: settings.derivatives_freshness_open_interest_seconds,
        Metric.LONG_SHORT: settings.derivatives_freshness_long_short_seconds,
        Metric.LIQUIDATIONS: settings.derivatives_freshness_liquidations_seconds,
    }[Metric(metric)]
