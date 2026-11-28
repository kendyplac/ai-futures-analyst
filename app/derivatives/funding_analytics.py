"""Descriptive funding-rate statistics over STORED data (Stage 7.1). Pure functions, no I/O.

Nothing here is a signal, a forecast or a recommendation: the output describes what the exchange
published. Units:

* raw rates are fractions per funding interval (0.0001 = 0.01 % per interval);
* rates with different intervals (OKX uses 8 h, 4 h, 1 h, ...) are NOT comparable as they are, so
  raw min / max / mean are only given when every point has the same known interval;
* ``normalized`` statistics use the simple (non-compounded) 8-hour equivalent
  ``rate x 8 h / interval`` of every point with a known interval; points without an interval are
  excluded and counted, never guessed;
* division-based values (mean, standard deviation, z-scores, percent change) carry 50 significant
  digits (units.ROUNDED_DIGITS) - they are rounded, not exact.

"Extreme" values are a purely statistical description: normalized points whose z-score against the
sample of the selected period has |z| >= ``zscore`` (default 3), only with at least ``min_samples``
points. They say nothing about what will happen next.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.derivatives.units import PeriodRate, change, fraction, rounded

EIGHT_HOURS = 8 * 3600


@dataclass(frozen=True, slots=True)
class FundingPoint:
    time: datetime  # settlement time (settled) or observation time (estimate)
    rate: Decimal  # fraction per funding interval
    interval_seconds: int | None


def points_from_rows(rows: list[Any], *, field: str) -> tuple[list[FundingPoint], int]:
    """Stored funding rows -> points of one value column ('realized_rate' or 'rate').
    Rows whose value is missing are excluded and counted (a missing value is never zero)."""
    if field not in ("rate", "realized_rate"):
        raise ValueError("field must be 'rate' or 'realized_rate'")
    points, missing = [], 0
    for r in rows:
        value = getattr(r, field)
        if value is None:
            missing += 1
            continue
        time = r.funding_time if r.kind == "settled" else r.event_time
        points.append(FundingPoint(time, value, r.interval_seconds))
    return sorted(points, key=lambda p: p.time), missing


def eight_hour_equivalent(point: FundingPoint) -> Decimal | None:
    if point.interval_seconds is None:
        return None
    return PeriodRate(fraction(point.rate), point.interval_seconds).rescaled(EIGHT_HOURS).rate.value


def _stats(values: list[tuple[datetime, Decimal]]) -> dict[str, Any]:
    lo = min(values, key=lambda v: (v[1], v[0]))
    hi = max(values, key=lambda v: (v[1], v[0]))
    total = sum((v for _, v in values), Decimal(0))  # exact: additions of finite decimals
    mean = rounded(lambda: total / len(values))
    return {"count": len(values), "min": lo[1], "min_time": lo[0], "max": hi[1], "max_time": hi[0], "mean": mean}


def summarize(points: list[FundingPoint], *, zscore: float = 3.0, min_samples: int = 10) -> dict[str, Any]:
    """Statistics of one instrument's funding points (already filtered to a period and as_of)."""
    if zscore <= 0 or min_samples < 2:
        raise ValueError("zscore must be > 0 and min_samples >= 2")
    if not points:
        return {"count": 0, "status": "NO_DATA", "latest": None}
    points = sorted(points, key=lambda p: p.time)
    latest = points[-1]
    out: dict[str, Any] = {
        "count": len(points), "status": "OK", "first_time": points[0].time, "last_time": latest.time,
        "units": {"raw": "fraction per funding interval", "normalized": "fraction per 8 h (simple scaling)"},
        "latest": {"time": latest.time, "rate": latest.rate, "interval_seconds": latest.interval_seconds,
                   "rate_8h_equivalent": eight_hour_equivalent(latest)},
    }
    if len(points) >= 2:
        prev = points[-2]
        same_interval = prev.interval_seconds is not None and prev.interval_seconds == latest.interval_seconds
        c = change(fraction(prev.rate), fraction(latest.rate))
        out["change_from_previous"] = {
            "previous_time": prev.time, "previous_rate": prev.rate, "absolute": c.absolute.value,
            "percent": c.percent.value if c.percent is not None else None,
            "comparable": same_interval,  # False: different/unknown intervals - compare normalized values
        }
    intervals = {p.interval_seconds for p in points}
    if len(intervals) == 1 and None not in intervals:
        out["raw"] = {**_stats([(p.time, p.rate) for p in points]), "interval_seconds": intervals.pop()}
    else:
        out["raw"] = None
        out["raw_unavailable_reason"] = "mixed or unknown funding intervals; use 'normalized'"
    norm = [(p.time, eight_hour_equivalent(p)) for p in points if p.interval_seconds is not None]
    out["excluded_unknown_interval"] = len(points) - len(norm)
    if not norm:
        out["normalized"] = None
        return out
    stats = _stats(norm)
    if len(norm) >= 2:
        mean = stats["mean"]
        var = rounded(lambda: sum(((v - mean) ** 2 for _, v in norm), Decimal(0)) / (len(norm) - 1))
        stdev = rounded(lambda: var.sqrt())
        stats["stdev"] = stdev
    else:
        stats["stdev"] = None
    if len(norm) < min_samples or not stats["stdev"]:
        stats["extremes"] = None
        stats["extremes_reason"] = (f"needs >= {min_samples} points with a known interval and non-zero spread "
                                    f"(have {len(norm)})")
    else:
        threshold = Decimal(str(zscore))
        extremes = []
        for t, v in norm:
            z = rounded(lambda: (v - stats["mean"]) / stats["stdev"])
            if abs(z) >= threshold:
                extremes.append({"time": t, "rate_8h_equivalent": v, "zscore": z})
        stats["extremes"] = extremes
        stats["zscore_threshold"] = threshold
    out["normalized"] = stats
    return out
