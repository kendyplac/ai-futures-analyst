"""Candle series preparation and data-quality checks (nothing is invented or zero-filled)."""

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.market_data.gaps import find_missing_ranges
from app.market_data.timeframes import Timeframe, to_millis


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
    unclosed_excluded: int = 0
    misaligned_removed: int = 0
    excluded_before_last_gap: int = 0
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


def _utc(moment: datetime) -> datetime:
    """Naive timestamps are UTC by convention; aware ones are converted to UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def build_series(
    rows: Iterable[Any],
    timeframe: Timeframe,
    *,
    include_provisional: bool = False,
    now: datetime | None = None,
    contiguous_only: bool = True,
) -> CandleSeries:
    """Build a clean, ascending series from candle-like objects (ORM rows or ``Candle``).

    * duplicates (same open_time): the last occurrence is kept and the count is reported;
    * invalid candles (non-finite or non-positive prices, high < low, close/open outside
      [low, high], negative volume) are dropped and reported - never repaired;
    * provisional (not final) candles are dropped unless explicitly included; with ``now`` given,
      a candle whose close_time is after ``now`` is treated as provisional too, whatever its
      stored flag says (clock skew or a wrongly flagged row must never enter as "closed");
    * timestamps are normalised to UTC; candles not aligned to the timeframe grid are invalid;
    * gaps are counted, and with ``contiguous_only`` (default) only the candles AFTER the last
      gap are analysed, because indicators computed across a gap are not meaningful.
    """
    s = CandleSeries(timeframe=timeframe)
    by_time: dict[datetime, Any] = {}
    in_future = 0
    for row in rows:
        closed = getattr(row, "is_final", True)
        if now is not None and _utc(row.close_time) > now:
            if closed:
                s.unclosed_excluded += 1 if not include_provisional else 0
            in_future += _utc(row.open_time) > now
            closed = False
        if not closed and not include_provisional:
            continue
        if not closed:
            row = _Provisional(row)
        t = _utc(row.open_time)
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
        if to_millis(t) % timeframe.milliseconds != 0:
            s.misaligned_removed += 1
            continue
        if not getattr(row, "is_final", True):
            s.provisional_count += 1
        s.open_time.append(t)
        s.close_time.append(_utc(row.close_time))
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
        s.gaps = [{"from": g.start, "to": g.end, "missing": g.missing_count} for g in missing[-5:]]
        if missing and contiguous_only:
            cut = s.open_time.index(missing[-1].end + timeframe.delta)
            s.excluded_before_last_gap = cut
            for name in ("open_time", "close_time", "open", "high", "low", "close", "volume"):
                setattr(s, name, getattr(s, name)[cut:])
            s.zero_volume = sum(1 for v in s.volume if v == 0)
            s.provisional_count = min(s.provisional_count, len(s.close))

    if s.duplicates_removed:
        s.warnings.append(DataWarning("DUPLICATE_CANDLES", f"{s.duplicates_removed} duplicate candle(s) ignored (last kept)"))
    if s.invalid_removed:
        s.warnings.append(DataWarning("INVALID_CANDLES", f"{s.invalid_removed} invalid candle(s) excluded from calculations"))
    if s.unclosed_excluded:
        s.warnings.append(DataWarning(
            "UNCLOSED_CANDLES_EXCLUDED",
            f"{s.unclosed_excluded} candle(s) stored as final but not closed yet at analysis time were excluded",
        ))
    if in_future:
        s.warnings.append(DataWarning(
            "CANDLES_IN_FUTURE",
            f"{in_future} candle(s) open after the current time; check the server clock (UTC) and the stored data",
        ))
    if s.misaligned_removed:
        s.warnings.append(DataWarning(
            "MISALIGNED_CANDLES", f"{s.misaligned_removed} candle(s) not aligned to the {timeframe.value} grid were excluded",
        ))
    if s.missing_candles:
        if contiguous_only and s.excluded_before_last_gap:
            msg = (f"{s.missing_candles} candle(s) missing in the loaded window; only the "
                   f"{len(s.close)} candles after the most recent gap are analysed "
                   f"({s.excluded_before_last_gap} older candles excluded)")
        else:
            msg = (f"{s.missing_candles} candle(s) missing inside the analysed window; indicators treat the "
                   "series as contiguous, so values around the gaps are distorted")
        s.warnings.append(DataWarning("MISSING_CANDLES", msg))
    if s.zero_volume:
        s.warnings.append(DataWarning("ZERO_VOLUME_CANDLES", f"{s.zero_volume} candle(s) with zero volume"))
    if s.provisional_count:
        s.warnings.append(DataWarning(
            "PROVISIONAL_CANDLE_INCLUDED",
            f"{s.provisional_count} still-forming candle(s) included on request; their values will change",
        ))
    return s


class _Provisional:
    """View of a row that must be treated as not final (e.g. not closed yet at ``now``)."""

    __slots__ = ("_row",)
    is_final = False

    def __init__(self, row: Any) -> None:
        self._row = row

    def __getattr__(self, name: str) -> Any:
        return getattr(self._row, name)
