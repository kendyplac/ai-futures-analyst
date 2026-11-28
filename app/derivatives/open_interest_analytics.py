"""Descriptive open-interest statistics over STORED data of ONE series (Stage 7.2). Pure functions.

A series is one instrument + one source + one period (the repository's required filters guarantee
this), so different intervals are never mixed. Each unit is analysed on its own and never combined
with another: ``contracts`` (OKX oi), ``coin`` (OKX oiCcy, with its currency) and ``usd`` (OKX oiUsd,
the exchange's own USD value - it moves with the price as well as with positions).

Formulas (per unit, using only points where that unit is present - a missing value is never 0):
* change(a -> b): absolute = b - a; percent = (b - a) / a x 100, only when a > 0 (else None);
* change_from_previous: the last two points; ``regular`` = their spacing equals the bar period;
* change_over_window: first -> last point of the selected window;
* min / max (with their times), mean = sum / n;
* missing_bars (bar series only): expected = (last_start - first_start) / period + 1, missing =
  expected - present; the first missing bar starts are listed;
* steps: percent changes between CONSECUTIVE bars exactly one period apart (gaps are skipped, never
  bridged); dynamics = how many of those steps went up / down / stayed flat;
* anomalies: steps whose z-score against all steps of the window satisfies |z| >= zscore (default
  3), with at least ``min_samples`` (10) steps and a non-zero spread; snapshot series (irregular
  spacing) get no anomaly detection.
Division-based values carry 50 significant digits (units.ROUNDED_DIGITS).

This describes what the exchange published. It is not a signal, not a forecast and not a
bullish/bearish reading: a rising or falling open interest is reported as a number only.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.derivatives.units import rounded

UNITS = ("contracts", "coin", "usd")


@dataclass(frozen=True, slots=True)
class OIPoint:
    time: datetime  # bar start (bar series) or exchange observation time (snapshots)
    contracts: Decimal | None
    coin: Decimal | None
    coin_ccy: str | None
    usd: Decimal | None
    usd_ccy: str | None


def row_points(rows: list[Any]) -> list[OIPoint]:
    return sorted((OIPoint(r.slot_time, r.oi_contracts, r.oi_coin, r.oi_coin_ccy, r.oi_usd, r.oi_usd_ccy) for r in rows),
                  key=lambda p: p.time)


def pct_change(old: Decimal, new: Decimal) -> Decimal | None:
    """Percent change; None when the base is not a positive number (undefined)."""
    if old is None or new is None or old <= 0:
        return None
    return rounded(lambda: (new - old) / old * 100)


def change(a: tuple[datetime, Decimal], b: tuple[datetime, Decimal], period_seconds: int) -> dict[str, Any]:
    elapsed = (b[0] - a[0]).total_seconds()
    return {"from_time": a[0], "to_time": b[0], "from": a[1], "to": b[1], "absolute": b[1] - a[1],
            "percent": pct_change(a[1], b[1]), "elapsed_seconds": elapsed,
            "regular": bool(period_seconds) and elapsed == period_seconds}


def _unit_values(points: list[OIPoint], unit: str) -> tuple[list[tuple[datetime, Decimal]], set[str | None]]:
    values = [(p.time, getattr(p, unit)) for p in points if getattr(p, unit) is not None]
    currencies = {getattr(p, f"{unit}_ccy") for p in points if getattr(p, unit) is not None} if unit != "contracts" else {None}
    return values, currencies


def _analyze_unit(points: list[OIPoint], unit: str, period_seconds: int, zscore: Decimal, min_samples: int) -> dict[str, Any]:
    values, currencies = _unit_values(points, unit)
    label = "contracts" if unit == "contracts" else ("coin" if unit == "coin" else "USD notional (exchange-reported)")
    out: dict[str, Any] = {"unit": label, "count": len(values), "missing_values": len(points) - len(values)}
    if unit != "contracts":
        if len(currencies) > 1:
            out.update(status="MIXED_CURRENCY", currencies=sorted(c or "" for c in currencies))
            return out  # different currencies are never combined
        out["currency"] = next(iter(currencies)) if currencies else None
    if not values:
        out["status"] = "NO_DATA"
        return out
    out["status"] = "OK"
    out["latest"] = {"time": values[-1][0], "value": values[-1][1]}
    if len(values) >= 2:
        out["change_from_previous"] = change(values[-2], values[-1], period_seconds)
        out["change_over_window"] = change(values[0], values[-1], period_seconds)
    lo = min(values, key=lambda v: (v[1], v[0]))
    hi = max(values, key=lambda v: (v[1], v[0]))
    total = sum((v for _, v in values), Decimal(0))
    out.update(min=lo[1], min_time=lo[0], max=hi[1], max_time=hi[0], mean=rounded(lambda: total / len(values)))
    if not period_seconds:
        out["anomalies"] = None
        out["anomalies_reason"] = "snapshot series are irregularly spaced; anomalies are computed for bar series only"
        return out
    out.update(step_statistics(values, period_seconds, zscore, min_samples))
    return out


def step_statistics(values: list[tuple[datetime, Decimal]], period_seconds: int, zscore: Decimal,
                    min_samples: int) -> dict[str, Any]:
    """Dynamics and z-score anomalies of the percent steps between CONSECUTIVE bars exactly one period
    apart (gaps skipped, never bridged; a step from a non-positive base has no percent and is skipped).
    Shared by the open-interest and long/short analytics."""
    out: dict[str, Any] = {}
    steps = []
    for a, b in zip(values, values[1:]):
        if (b[0] - a[0]).total_seconds() == period_seconds:
            pct = pct_change(a[1], b[1])
            if pct is not None:
                steps.append((a[0], b[0], pct))
    out["dynamics"] = {"regular_steps": len(steps), "up": sum(1 for s in steps if s[2] > 0),
                       "down": sum(1 for s in steps if s[2] < 0), "flat": sum(1 for s in steps if s[2] == 0)}
    if len(steps) < min_samples:
        out["anomalies"] = None
        out["anomalies_reason"] = f"needs >= {min_samples} consecutive one-period steps (have {len(steps)})"
        return out
    mean = rounded(lambda: sum((s[2] for s in steps), Decimal(0)) / len(steps))
    var = rounded(lambda: sum(((s[2] - mean) ** 2 for s in steps), Decimal(0)) / (len(steps) - 1))
    stdev = rounded(lambda: var.sqrt())
    out["step_percent_mean"], out["step_percent_stdev"] = mean, stdev
    if stdev == 0:
        out["anomalies"] = None
        out["anomalies_reason"] = "no spread in step changes"
        return out
    found = []
    for prev_t, t, pct in steps:
        z = rounded(lambda: (pct - mean) / stdev)
        if abs(z) >= zscore:
            found.append({"time": t, "previous_time": prev_t, "percent_change": pct, "zscore": z})
    out["anomalies"], out["zscore_threshold"] = found, zscore
    return out


def missing_bars(points: list[Any], period_seconds: int, max_list: int = 10) -> dict[str, Any] | None:
    if not period_seconds or len(points) < 2:
        return None
    first, last = points[0].time, points[-1].time
    expected = int((last - first).total_seconds() // period_seconds) + 1
    present = {p.time for p in points}
    gaps = []
    t, step = first, timedelta(seconds=period_seconds)
    while t <= last and len(gaps) < max_list:
        if t not in present:
            gaps.append(t)
        t += step
    return {"expected": expected, "present": len(present), "missing": max(0, expected - len(present)),
            "first_missing_starts": gaps}


def analyze(points: list[OIPoint], *, period_seconds: int, units: tuple[str, ...] = UNITS, zscore: float = 3.0,
            min_samples: int = 10) -> dict[str, Any]:
    if zscore <= 0 or min_samples < 2:
        raise ValueError("zscore must be > 0 and min_samples >= 2")
    bad = [u for u in units if u not in UNITS]
    if bad or not units:
        raise ValueError(f"units must be a non-empty subset of {UNITS}")
    points = sorted(points, key=lambda p: p.time)
    if not points:
        return {"count": 0, "status": "NO_DATA", "units": {u: {"status": "NO_DATA"} for u in units}}
    threshold = Decimal(str(zscore))
    return {
        "count": len(points), "status": "OK", "first_time": points[0].time, "last_time": points[-1].time,
        "period_seconds": period_seconds, "missing_bars": missing_bars(points, period_seconds),
        "units": {u: _analyze_unit(points, u, period_seconds, threshold, min_samples) for u in units},
    }
