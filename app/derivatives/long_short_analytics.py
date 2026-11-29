"""Descriptive statistics of ONE long/short ratio series (Stage 7.3). Pure functions: no network, no DB.

A series is one dataset (accounts / top_accounts / top_positions / currency_accounts) + one symbol or
currency + one bar size (the repository's required filters guarantee this), so datasets, scopes and
periods are never mixed. The ratio is the exchange's value as published (dimensionless, not percent).

Formulas (missing bars are skipped, never treated as 0):
* change(a -> b): absolute = b - a; percent = (b - a) / a x 100, only when a > 0 (else None);
* change_from_previous: the last two bars (``regular`` = exactly one period apart);
  change_over_window: first -> last bar of the window;
* min / max (with their times), mean = sum / n;
* missing_bars: expected = (last_start - first_start) / period + 1, missing = expected - present;
* dynamics / anomalies: percent steps between consecutive bars exactly one period apart (gaps never
  bridged); anomalies are steps with |z| >= zscore (default 3) against the window's steps, with at
  least ``min_samples`` (10) steps and a non-zero spread;
* CALCULATED shares (labelled, never stored, never replacing the ratio), for any finite ratio >= 0:
  long_share = ratio / (1 + ratio), short_share = 1 / (1 + ratio). For account datasets they are
  shares of ACCOUNTS; for top_positions shares of POSITION SIZE.
Division-based values carry 50 significant digits (units.ROUNDED_DIGITS).

Not a signal: a ratio above 1 is not "bullish", below 1 not "bearish", a change does not prove a
capital flow, and a top-trader ratio is neither a forecast nor a ratio of all participants.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.derivatives.open_interest_analytics import (
    change,
    missing_bars,
    step_statistics,
)
from app.derivatives.units import rounded

SHARE_OF = {"accounts": "accounts", "top_accounts": "accounts (top 5% traders)",
            "top_positions": "position size (top 5% traders)", "currency_accounts": "accounts (currency aggregate)"}


@dataclass(frozen=True, slots=True)
class LSPoint:
    time: datetime  # bar start
    ratio: Decimal | None


def shares(value: Decimal | None) -> dict[str, Decimal] | None:
    """long_share = r / (1 + r), short_share = 1 / (1 + r) for a finite r >= 0 (r = 0 gives exactly 0 and 1:
    no long accounts / position). None for a missing, non-Decimal, negative or non-finite r (undefined)."""
    if value is None or not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        return None
    return {"long_share": rounded(lambda: value / (1 + value)), "short_share": rounded(lambda: 1 / (1 + value))}


def analyze(points: list[LSPoint], *, period_seconds: int, dataset: str, zscore: float = 3.0,
            min_samples: int = 10) -> dict[str, Any]:
    if zscore <= 0 or min_samples < 2:
        raise ValueError("zscore must be > 0 and min_samples >= 2")
    if dataset not in SHARE_OF:
        raise ValueError(f"unknown dataset {dataset!r}")
    if period_seconds <= 0:
        raise ValueError("long/short series are bar series: period_seconds must be > 0")
    points = sorted(points, key=lambda p: p.time)
    values = [(p.time, p.ratio) for p in points if p.ratio is not None]
    out: dict[str, Any] = {"dataset": dataset, "period_seconds": period_seconds, "count": len(values),
                           "missing_values": len(points) - len(values)}
    if not values:
        out["status"] = "NO_DATA"
        return out
    lo = min(values, key=lambda v: (v[1], v[0]))
    hi = max(values, key=lambda v: (v[1], v[0]))
    total = sum((v for _, v in values), Decimal(0))
    calc = shares(values[-1][1])
    out.update(
        status="OK", first_time=values[0][0], last_time=values[-1][0],
        latest={"time": values[-1][0], "ratio": values[-1][1]},
        previous={"time": values[-2][0], "ratio": values[-2][1]} if len(values) >= 2 else None,
        min=lo[1], min_time=lo[0], max=hi[1], max_time=hi[0], mean=rounded(lambda: total / len(values)),
        missing_bars=missing_bars(points, period_seconds),
        latest_calculated_shares=None if calc is None else {
            **calc, "share_of": SHARE_OF[dataset],
            "label": "calculated from the ratio: r / (1 + r) and 1 / (1 + r); not stored, not a replacement"},
    )
    if calc is None:
        out["latest_calculated_shares_reason"] = "shares are not defined for a missing, negative or non-finite ratio"
    if len(values) >= 2:
        out["change_from_previous"] = change(values[-2], values[-1], period_seconds)
        out["change_over_window"] = change(values[0], values[-1], period_seconds)
    out.update(step_statistics(values, period_seconds, Decimal(str(zscore)), min_samples))
    return out
