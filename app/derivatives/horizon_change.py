"""Shared horizon-change machinery: the exact-end bar series, statuses and change arithmetic. Pure: no I/O.

Moved UNCHANGED from Stage 7.5-B.1 ``oi_price`` (Stage 7.5-B.2, D1) so the open-interest, long/short and
funding analytics share one implementation; ``oi_price`` imports it, its behaviour is frozen by
``tests/test_derivatives_oi_price_golden.py``. The only addition is ``BarSeries.label`` (the series name in
the NO_DATA reason, "open-interest" for ``oi_price``, so its messages are byte-identical).

* ``ChangeStatus`` / ``Direction`` / ``ValueChange``: see ``oi_price`` for their meaning;
* ``value_change``: absolute = exact (``units.exact``), percent = absolute x 100 / |start| rounded to 50
  digits (``units.rounded``), None for a zero start; an extreme value is INVALID, never an exception;
* ``BarSeries``: the usable buckets of one bar series as known at ``as_of`` (``alignment.select_buckets``),
  keyed by ``period_end``; ``gate`` finds the fresh latest bucket, ``start_for`` the bucket ending exactly
  one horizon earlier (nothing interpolated or substituted).
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar

from app.derivatives.alignment import HORIZONS, AlignmentReport, select_buckets
from app.derivatives.freshness import FreshnessStatus, assess
from app.derivatives.models import as_utc
from app.derivatives.units import UnitError, exact, rounded

REJECTED_COUNTERS = ("buckets_not_interval", "buckets_wrong_length", "buckets_not_final", "buckets_not_available",
                     "buckets_duplicate", "buckets_ambiguous_candle", "candles_not_final", "candles_after_as_of",
                     "candles_inconsistent", "candles_conflicting")


class ChangeStatus(StrEnum):
    OK = "OK"
    NO_DATA = "NO_DATA"
    STALE = "STALE"
    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    MISSING_VALUE = "MISSING_VALUE"
    UNALIGNED = "UNALIGNED"
    UNSUPPORTED = "UNSUPPORTED"
    INVALID = "INVALID"


class Direction(StrEnum):
    UP = "UP"
    DOWN = "DOWN"
    FLAT = "FLAT"


def direction(absolute: Decimal) -> Direction:
    return Direction.UP if absolute > 0 else Direction.DOWN if absolute < 0 else Direction.FLAT


@dataclass(frozen=True, slots=True)
class ValueChange:
    """A change between two instants of one series: exact absolute, rounded percent (None for a 0 start)."""

    from_time: datetime
    to_time: datetime
    from_value: Decimal
    to_value: Decimal
    absolute: Decimal
    percent: Decimal | None
    direction: Direction

    def as_dict(self) -> dict[str, Any]:
        return {"from_time": self.from_time, "to_time": self.to_time, "from_value": self.from_value,
                "to_value": self.to_value, "absolute": self.absolute, "percent": self.percent,
                "direction": self.direction.value}


class Fail(Exception):
    def __init__(self, status: ChangeStatus, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


def check_horizons(horizons: Mapping[str, int] | None) -> dict[str, int]:
    chosen = dict(HORIZONS if horizons is None else horizons)
    if not chosen or any(isinstance(s, bool) or not isinstance(s, int) or s <= 0 for s in chosen.values()):
        raise ValueError("horizons must map names to positive whole seconds")
    return chosen


def check_max_age(max_age_seconds: float) -> None:
    if (isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds) or max_age_seconds < 0):
        raise ValueError(f"max_age_seconds must be a finite number >= 0, got {max_age_seconds!r}")


def rejected(report: AlignmentReport) -> dict[str, int]:
    return {name: getattr(report, name) for name in REJECTED_COUNTERS if getattr(report, name)}


def value_change(t0: datetime, t1: datetime, v0: Decimal, v1: Decimal, what: str) -> ValueChange:
    """Exact absolute change, rounded percent. An extreme value (not exactly representable, or a percent
    outside the Decimal exponent range) is INVALID, never an exception."""
    try:
        absolute = exact(lambda: v1 - v0, "change")
        pct = None if v0 == 0 else rounded(lambda: absolute * 100 / abs(v0))
    except (UnitError, ArithmeticError) as exc:
        detail = str(exc) if isinstance(exc, UnitError) else type(exc).__name__
        raise Fail(ChangeStatus.INVALID, f"{what} change cannot be computed ({detail})") from None
    return ValueChange(t0, t1, v0, v1, absolute, pct, direction(absolute))


class BarSeries:
    """The usable buckets of one series as known at ``as_of``, keyed by ``period_end``.

    ``bar`` is the bucket length; ``refusal`` (with ``bar`` None) makes every horizon fail with that status.
    Subclasses set ``label`` (the series name used in reasons)."""

    label: ClassVar[str] = ""

    def __init__(self, buckets: Sequence[Any], bar: timedelta | None, refusal: Fail | None, as_of: datetime,
                 max_age_seconds: float) -> None:
        if not self.label:
            raise TypeError("BarSeries subclasses must set a label")
        self.as_of = as_utc(as_of, "as_of")
        self.max_age, self.bar, self.refusal = max_age_seconds, bar, refusal
        self.by_end: dict[datetime, Any] = {}
        self.ambiguous: set[datetime] = set()
        report = AlignmentReport()
        if bar is not None:
            if max_age_seconds < bar.total_seconds():
                raise ValueError(f"max_age_seconds ({max_age_seconds}) is below one bar ({bar.total_seconds():g}s): "
                                 "a healthy final bucket is routinely that old; use about bar + finality grace + tolerance")
            for end, group in select_buckets(buckets, bar, self.as_of, report).items():
                if len(group) == 1:
                    self.by_end[end] = group[0]
                else:  # one row per slot is the key: a repeat cannot be told apart, so none is used
                    self.ambiguous.add(end)
                    report.buckets_duplicate += len(group)
        self.rejected = rejected(report)

    def explain(self, message: str) -> str:
        if not self.rejected:
            return message
        return f"{message} [rejected input rows: {', '.join(f'{k}={v}' for k, v in self.rejected.items())}]"

    def gate(self, horizon_seconds: int) -> datetime:
        """The latest bucket end if the series can answer this horizon at all; else Fail."""
        if self.refusal is not None:
            raise self.refusal
        bar_seconds = int(self.bar.total_seconds())
        if horizon_seconds % bar_seconds:
            raise Fail(ChangeStatus.UNSUPPORTED,
                       f"a {horizon_seconds}s horizon is not a whole number of {bar_seconds}s bars")
        if not self.by_end and not self.ambiguous:
            raise Fail(ChangeStatus.NO_DATA, self.explain(f"no usable {self.label} bucket at as_of"))
        latest = max([*self.by_end, *self.ambiguous])
        if latest in self.ambiguous:
            raise Fail(ChangeStatus.INVALID, f"several buckets claim the latest period ending {latest.isoformat()}")
        fresh = assess(as_of=self.as_of, max_age_seconds=self.max_age, latest_event_time=latest,
                       latest_available_at=as_utc(self.by_end[latest].available_at, "available_at"))
        if fresh.status is FreshnessStatus.STALE:
            raise Fail(ChangeStatus.STALE, self.explain(fresh.reason or "stale"))
        return latest

    def start_for(self, latest: datetime, horizon_seconds: int) -> datetime:
        start = latest - timedelta(seconds=horizon_seconds)
        if start in self.ambiguous:
            raise Fail(ChangeStatus.INVALID, f"several buckets claim the start period ending {start.isoformat()}")
        if start not in self.by_end:
            raise Fail(ChangeStatus.INSUFFICIENT_HISTORY, self.explain(
                f"no bucket ending exactly {start.isoformat()} (nothing is interpolated or substituted)"))
        return start
