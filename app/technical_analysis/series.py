"""Candle series preparation and data-quality checks (nothing is invented or zero-filled)."""

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.market_data.gaps import find_missing_ranges
from app.market_data.timeframes import Timeframe


@dataclass(frozen=True, slots=True)
class DataWarning:
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(slots=True)
class CandleSeries:
    timeframe: Timeframe
    open_time: list[datetime] = field(default_factory=list)
    close_time: list[datetime] = field(default_factory=list)
    open: list[float] = field(default_factory=list)
    high: list[float] = field(default_factory=list)
    low: list[float] = field(default_factory=list)
    close: list[float] = field(default_factory=list)
    volume: list[float] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)
    provisional_count: int = 0
    duplicates_removed: int = 0
    invalid_removed: int = 0
    zero_volume: int = 0
    missing_candles: int = 0
    gaps: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[DataWarning] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.close)


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)  # Decimal (database) or float (in-memory candles)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return f if math.isfinite(f) else None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def build_series(rows: Iterable[Any], timeframe: Timeframe, *, include_provisional: bool = False) -> CandleSeries:
    """Build a clean, ascending series from candle-like objects (ORM rows or ``Candle``).

    * duplicates (same open_time): the last occurrence is kept and the count is reported;
    * invalid candles (non-finite or non-positive prices, high < low, close/open outside
      [low, high], negative volume) are dropped and reported - never repaired;
    * provisional (not final) candles are dropped unless explicitly included;
    * gaps between consecutive candles are counted as missing candles.
    """
    s = CandleSeries(timeframe=timeframe)
    by_time: dict[datetime, Any] = {}
    seen = 0
    for row in rows:
        seen += 1
        if not getattr(row, "is_final", True) and not include_provisional:
            continue
        t = _aware(row.open_time)
        if t in by_time:
            s.duplicates_removed += 1
        by_time[t] = row
    for t in sorted(by_time):
        row = by_time[t]
        o, h, lo, c, v = (_num(getattr(row, f)) for f in ("open", "high", "low", "close", "volume"))
        valid = (
            None not in (o, h, lo, c, v)
            and min(o, h, lo, c) > 0  # type: ignore[type-var]
            and h >= lo and lo <= o <= h and lo <= c <= h  # type: ignore[operator]
            and v >= 0  # type: ignore[operator]
        )
        if not valid:
            s.invalid_removed += 1
            continue
        if not getattr(row, "is_final", True):
            s.provisional_count += 1
        s.open_time.append(t)
        s.close_time.append(_aware(row.close_time))
        s.open.append(o)  # type: ignore[arg-type]
        s.high.append(h)  # type: ignore[arg-type]
        s.low.append(lo)  # type: ignore[arg-type]
        s.close.append(c)  # type: ignore[arg-type]
        s.volume.append(v)  # type: ignore[arg-type]
        if v == 0:
            s.zero_volume += 1
        src = getattr(row, "source", None)
        if src:
            s.sources.add(src)

    if s.open_time:
        missing = find_missing_ranges(s.open_time, timeframe, s.open_time[0], s.open_time[-1])
        s.missing_candles = sum(g.missing_count for g in missing)
        s.gaps = [{"from": g.start, "to": g.end, "missing": g.missing_count} for g in missing[:5]]

    if s.duplicates_removed:
        s.warnings.append(DataWarning("DUPLICATE_CANDLES", f"{s.duplicates_removed} duplicate candle(s) ignored (last kept)"))
    if s.invalid_removed:
        s.warnings.append(DataWarning("INVALID_CANDLES", f"{s.invalid_removed} invalid candle(s) excluded from calculations"))
    if s.missing_candles:
        s.warnings.append(DataWarning(
            "MISSING_CANDLES",
            f"{s.missing_candles} candle(s) missing inside the analysed window; indicators treat the "
            "series as contiguous, so values around the gaps are distorted",
        ))
    if s.zero_volume:
        s.warnings.append(DataWarning("ZERO_VOLUME_CANDLES", f"{s.zero_volume} candle(s) with zero volume"))
    if s.provisional_count:
        s.warnings.append(DataWarning(
            "PROVISIONAL_CANDLE_INCLUDED",
            f"{s.provisional_count} still-forming candle(s) included on request; their values will change",
        ))
    return s
