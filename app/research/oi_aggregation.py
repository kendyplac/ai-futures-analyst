"""Deriving 4H open interest from 1H observations (Stage 13.5) - and checking the derivation against the native
OKX 4H series. Pure: works on stored rows already read point-in-time by the caller.

Semantics (why this is not a sum):

* open interest is a STOCK - the number of open contracts at an instant - not a flow. Adding hourly values would
  count the same contracts up to four times. OKX's open-interest history bar carries the value at the END of its
  period (Stage 7.2 verified that the forming bar already holds the latest value);
* so the 4H value at a 4H boundary ``B`` (a multiple of 4 hours in UTC: 00:00, 04:00, ... - OKX's 4H bars, aligned
  to UTC+8, share this grid) is the 1H observation whose period ENDS at ``B``: "last observation of the window", at
  exactly that instant. Nothing is interpolated, averaged, forward-filled or taken from a neighbouring hour;
* no aligned 1H observation at ``B`` -> no 4H value at ``B`` (reported as missing, with how many of the window's
  four hourly observations exist);
* point in time: a derived bar exists for ``as_of`` only if its source observation is final, ``available_at <=
  as_of`` and ``period_end <= as_of`` - exactly the rule the Stage 7.5 analytics apply to native bars. A 4H window
  that has not ended is incomplete and never derived.

Evidence (2026-12-01, real OKX data, 60 days): the derived value equals the native OKX 4H value at 341 of 360 4H
boundaries for BTC-USDT-SWAP and 346 of 360 for ETH-USDT-SWAP; the others differ by at most 0.14 % (all three
units). OKX's native 4H snapshot is therefore not always the hourly snapshot at the same boundary: the derivation is
a close approximation, NOT a substitute. The native 4H series exists (about 90 days are served) and is what the
production rules read, so the derivation stays a cross-check and is not wired into the signal rules.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

H1 = timedelta(hours=1)
H4 = timedelta(hours=4)
UNITS = ("oi_contracts", "oi_coin", "oi_usd")
DERIVED_SOURCE = "derived_4H_from_okx_rubik_oi_1H"


@dataclass(frozen=True)
class DerivedBar:
    period_start: datetime
    period_end: datetime
    available_at: datetime
    source_slot: datetime  # the 1H observation used (its period_start)
    hourly_observations: int  # of the window's 4 (information only; the value needs just the last)
    values: dict[str, Decimal | None]


def is_4h_boundary(t: datetime) -> bool:
    t = t.astimezone(UTC)
    return t.minute == 0 and t.second == 0 and t.microsecond == 0 and t.hour % 4 == 0


def _usable(row: Any, as_of: datetime) -> bool:
    return bool(row.is_final) and row.available_at <= as_of and row.period_end <= as_of and \
        row.period_end - row.period_start == H1


def derive_4h(rows_1h: list[Any], *, as_of: datetime, start: datetime, end: datetime) -> dict[str, Any]:
    """4H bars with period_end in (start, end], from 1H rows, as known at ``as_of``."""
    usable = [r for r in rows_1h if _usable(r, as_of)]
    by_end = {r.period_end: r for r in usable}
    first = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    first += timedelta(hours=(4 - first.hour % 4) % 4)
    if first <= start:
        first += H4
    bars, missing, incomplete = [], [], []
    b = first
    while b <= end:
        if b > as_of:
            incomplete.append(b)  # the window has not ended at as_of: never derived
        elif b in by_end:
            src = by_end[b]
            present = sum(1 for k in range(4) if b - H1 * k in by_end)
            bars.append(DerivedBar(b - H4, b, src.available_at, src.period_start, present,
                                   {u: getattr(src, u) for u in UNITS}))
        else:
            missing.append({"period_end": b, "hourly_observations": sum(1 for k in range(4) if b - H1 * k in by_end)})
        b += H4
    return {"source": DERIVED_SOURCE, "method": "last 1H observation of each 4H window, at the exact boundary",
            "bars": bars, "missing": missing, "incomplete": incomplete}


def consistency(derived: list[DerivedBar], native_4h: list[Any], *, as_of: datetime) -> dict[str, Any]:
    """Compares derived bars with native OKX 4H bars at the same boundaries, unit by unit, exactly."""
    native = {r.period_end: r for r in native_4h if bool(r.is_final) and r.available_at <= as_of
              and r.period_end <= as_of and r.period_end - r.period_start == H4}
    der = {d.period_end: d for d in derived}
    both = sorted(set(native) & set(der))
    exact = 0
    worst: Decimal | None = None
    mismatches = []
    for t in both:
        diffs = {}
        for u in UNITS:
            a, b = der[t].values[u], getattr(native[t], u)
            if a is None or b is None:
                continue
            if a != b:
                rel = abs(a - b) / abs(b) if b else None
                diffs[u] = {"derived": a, "native": b, "relative": rel}
                if rel is not None:
                    worst = rel if worst is None or rel > worst else worst
        if diffs:
            mismatches.append({"period_end": t, "differences": diffs})
        else:
            exact += 1
    return {"compared": len(both), "exact_matches": exact, "mismatches": mismatches[:50],
            "mismatch_count": len(mismatches), "max_relative_difference": worst,
            "only_native": len(set(native) - set(der)), "only_derived": len(set(der) - set(native)),
            "verdict": ("derived = native at every compared boundary" if both and exact == len(both) else
                        "no common boundaries" if not both else "derived and native differ - do not substitute")}
