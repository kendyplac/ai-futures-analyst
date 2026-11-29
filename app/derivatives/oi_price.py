"""Stage 7.5-B.1: open-interest change and price-vs-OI comparison over matching horizons. Pure: no I/O.

Inputs are stored rows already read point-in-time by the caller (``DerivativesRepository``); this module
never reads storage, the network or the clock. ``as_of`` is explicit and judged exactly as in
``alignment.align`` (``select_buckets`` is shared): a bucket counts only if it is a final interval of
exactly one bar, ``available_at <= as_of`` and ``period_end <= as_of``. Candles count only if final,
consistent and ended by ``as_of``. Nothing after ``as_of`` is ever read. Rows missing a required attribute
raise ValueError (fail closed, as in ``align``); malformed VALUES give INVALID.

Two entry points
* ``open_interest_changes``: OI only. It needs NO candles, so the bar length is the OKX period's own
  duration (``OkxSwapAdapter.OI_HISTORY_PERIODS``) and any listed period works, including ``1D`` (UTC+8
  bars): candle timezone alignment is irrelevant to an OI-only change. A period that is not an OKX OI
  period is UNSUPPORTED.
* ``price_oi_analysis``: OI vs price. Strict candle alignment (``alignment.map_timeframe``): ``1H``,
  ``4H``, ``1Dutc`` only; ``1D`` is UNALIGNED (its buckets end 8 hours off the candles), others UNSUPPORTED.

Method (per horizon in ``alignment.HORIZONS``: 1h, 4h, 24h)
* the LATEST point is the newest usable bucket (identified by its ``period_end``);
* the START point is the bucket ending exactly ``horizon`` earlier. Nothing is interpolated, forward-filled
  or replaced by the nearest bucket; a missing start is INSUFFICIENT_HISTORY;
* a horizon must be a whole number of bars (1h on 4H bars, 1h/4h on 1D bars: UNSUPPORTED);
* OI change: absolute = exact (``units.exact``), percent = absolute / |start| x 100 rounded to 50 digits
  (``units.rounded``), None when the start is 0; one OI unit at a time (contracts / coin / usd), never
  mixed; the currency must be the same at both points;
* price = the candle CLOSE paired with the bucket by ``align`` (the candle ending when the bucket ends), at
  the same two instants as the OI; the change is computed the same way;
* directions use the SIGN of the exact absolute change (UP / DOWN / FLAT); percentages never decide, so a
  zero base cannot block or distort a classification. No threshold: any non-zero change counts.

``max_age_seconds`` (required; there is NO default): the oldest acceptable age of the newest usable bucket,
measured from its ``period_end`` to ``as_of``; older is STALE (inclusive: age == limit is fresh). A final
bucket is normally up to one whole bar old (and the exchange needs the finality grace after it), so the
limit is per PERIOD and must be at least one bar (ValueError otherwise): use roughly bar + finality grace +
a collection tolerance. The global ``derivatives_freshness_open_interest_seconds`` (900 s) judges snapshots,
not bars, and is NOT meant for bar series: for a 1H series it would be STALE for 45 of every 60 minutes,
for a 4H or 1D series almost always. This module does not read settings.

States (``ChangeStatus``): OK; NO_DATA (nothing usable at as_of); STALE (newest bucket too old);
INSUFFICIENT_HISTORY (the start bucket or candle does not exist); MISSING_VALUE (the bucket exists but has
no value in the requested OI unit: not a history problem); UNALIGNED / UNSUPPORTED (period, or a horizon
that is not a whole number of bars); INVALID (ambiguous duplicates, unit/currency conflict, negative OI, a
non-positive price, or a change that cannot be computed, e.g. extreme Decimals). A non-OK status never
carries numbers: nothing is fabricated.

``rejected`` (every result): the non-zero counters of ``alignment.AlignmentReport`` for the whole input
(e.g. ``buckets_not_final``: a provisional newest bucket was NOT used and an older one may stand in;
``buckets_wrong_length``, ``buckets_not_available``, ``buckets_duplicate``, ``candles_*``). They describe
the series at ``as_of``, not one horizon, and are repeated in the reason of NO_DATA / STALE /
INSUFFICIENT_HISTORY.

``combination`` is set only when status is OK and both directions are UP/DOWN. It is a DESCRIPTION of two
measured changes. It does not say who opened or closed positions, who is long or short, or what happens
next; open interest in USD also moves with price alone. Not a signal, not a recommendation.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from app.derivatives.alignment import (
    HORIZONS,
    AlignmentReport,
    _require,
    align,
    map_timeframe,
    select_buckets,
)
from app.derivatives.freshness import FreshnessStatus, assess
from app.derivatives.models import as_utc
from app.derivatives.units import (
    Quantity,
    UnitError,
    coin,
    contracts,
    exact,
    parse_decimal,
    rounded,
    usd_notional,
)
from app.market_data.okx import OkxSwapAdapter

OI_UNITS = ("contracts", "coin", "usd")
_UNIT_ATTRS = {"contracts": ("oi_contracts",), "coin": ("oi_coin", "oi_coin_ccy"), "usd": ("oi_usd", "oi_usd_ccy")}
_REJECTED_COUNTERS = ("buckets_not_interval", "buckets_wrong_length", "buckets_not_final", "buckets_not_available",
                      "buckets_duplicate", "buckets_ambiguous_candle", "candles_not_final", "candles_after_as_of",
                      "candles_inconsistent", "candles_conflicting")
MEANING = ("Describes the measured change of open interest and of price over the same horizon. It is not a "
           "signal and does not identify who opened or closed positions or what comes next.")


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


class Combination(StrEnum):
    PRICE_UP_OI_UP = "price_up_oi_up"
    PRICE_UP_OI_DOWN = "price_up_oi_down"
    PRICE_DOWN_OI_UP = "price_down_oi_up"
    PRICE_DOWN_OI_DOWN = "price_down_oi_down"


_COMBINATIONS = {(Direction.UP, Direction.UP): Combination.PRICE_UP_OI_UP,
                 (Direction.UP, Direction.DOWN): Combination.PRICE_UP_OI_DOWN,
                 (Direction.DOWN, Direction.UP): Combination.PRICE_DOWN_OI_UP,
                 (Direction.DOWN, Direction.DOWN): Combination.PRICE_DOWN_OI_DOWN}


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


@dataclass(frozen=True, slots=True)
class OIChange:
    horizon: str
    status: ChangeStatus
    reason: str | None = None
    unit: str | None = None
    currency: str | None = None
    change: ValueChange | None = None
    rejected: dict[str, int] = field(default_factory=dict)  # see the module docstring

    def as_dict(self) -> dict[str, Any]:
        return {"horizon": self.horizon, "status": self.status.value, "reason": self.reason, "unit": self.unit,
                "currency": self.currency, "change": self.change.as_dict() if self.change else None,
                "rejected": dict(self.rejected)}


@dataclass(frozen=True, slots=True)
class PriceOIResult:
    horizon: str
    status: ChangeStatus
    reason: str | None = None
    oi: OIChange | None = None
    price: ValueChange | None = None
    combination: Combination | None = None
    note: str | None = None  # why no combination although the data are OK (a FLAT side)
    rejected: dict[str, int] = field(default_factory=dict)  # see the module docstring

    def as_dict(self) -> dict[str, Any]:
        return {"horizon": self.horizon, "status": self.status.value, "reason": self.reason,
                "oi": self.oi.as_dict() if self.oi else None, "price": self.price.as_dict() if self.price else None,
                "combination": self.combination.value if self.combination else None, "note": self.note,
                "rejected": dict(self.rejected), "meaning": MEANING}


class _Fail(Exception):
    def __init__(self, status: ChangeStatus, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


# ------------------------------------------------------------------ helpers


def _horizons(horizons: Mapping[str, int] | None) -> dict[str, int]:
    chosen = dict(HORIZONS if horizons is None else horizons)
    if not chosen or any(isinstance(s, bool) or not isinstance(s, int) or s <= 0 for s in chosen.values()):
        raise ValueError("horizons must map names to positive whole seconds")
    return chosen


def _check_args(unit: str, max_age_seconds: float) -> None:
    if unit not in OI_UNITS:
        raise ValueError(f"unit must be one of {OI_UNITS}")
    if (isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds) or max_age_seconds < 0):
        raise ValueError(f"max_age_seconds must be a finite number >= 0, got {max_age_seconds!r}")


def _rejected(report: AlignmentReport) -> dict[str, int]:
    return {name: getattr(report, name) for name in _REJECTED_COUNTERS if getattr(report, name)}


def _oi_quantity(row: Any, unit: str) -> Quantity | None:
    """The row's OI in ONE unit as a Quantity (None if that unit is absent: a missing value is never 0)."""
    value_attr, *ccy_attr = _UNIT_ATTRS[unit]
    value = getattr(row, value_attr)
    if value is None:
        return None
    try:
        if unit == "contracts":
            q = contracts(value)
        else:
            ccy = getattr(row, ccy_attr[0]) or ""
            q = coin(value, ccy) if unit == "coin" else usd_notional(value, ccy)
    except UnitError as exc:
        raise _Fail(ChangeStatus.INVALID, f"open interest value rejected: {exc}") from None
    if q.value < 0:
        raise _Fail(ChangeStatus.INVALID, "open interest cannot be negative")
    return q


def _price_of(candle: Any) -> Decimal:
    try:
        px = parse_decimal(candle.close, "close")
    except UnitError as exc:
        raise _Fail(ChangeStatus.INVALID, f"candle close rejected: {exc}") from None
    if px <= 0:
        raise _Fail(ChangeStatus.INVALID, "candle close must be > 0")
    return px


def _value_change(t0: datetime, t1: datetime, v0: Decimal, v1: Decimal, what: str) -> ValueChange:
    """Exact absolute change, rounded percent. An extreme value (not exactly representable, or a percent
    outside the Decimal exponent range) is INVALID, never an exception."""
    try:
        absolute = exact(lambda: v1 - v0, "change")
        pct = None if v0 == 0 else rounded(lambda: absolute * 100 / abs(v0))
    except (UnitError, ArithmeticError) as exc:
        detail = str(exc) if isinstance(exc, UnitError) else type(exc).__name__
        raise _Fail(ChangeStatus.INVALID, f"{what} change cannot be computed ({detail})") from None
    return ValueChange(t0, t1, v0, v1, absolute, pct, direction(absolute))


class _Series:
    """The usable buckets of one series as known at ``as_of``, keyed by ``period_end``.

    ``bar`` is the bucket length; ``refusal`` (with ``bar`` None) makes every horizon fail with that status."""

    def __init__(self, buckets: Sequence[Any], bar: timedelta | None, refusal: _Fail | None, as_of: datetime,
                 max_age_seconds: float) -> None:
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
        self.rejected = _rejected(report)

    def _explain(self, message: str) -> str:
        if not self.rejected:
            return message
        return f"{message} [rejected input rows: {', '.join(f'{k}={v}' for k, v in self.rejected.items())}]"

    def gate(self, horizon_seconds: int) -> datetime:
        """The latest bucket end if the series can answer this horizon at all; else _Fail."""
        if self.refusal is not None:
            raise self.refusal
        bar_seconds = int(self.bar.total_seconds())
        if horizon_seconds % bar_seconds:
            raise _Fail(ChangeStatus.UNSUPPORTED,
                        f"a {horizon_seconds}s horizon is not a whole number of {bar_seconds}s bars")
        if not self.by_end and not self.ambiguous:
            raise _Fail(ChangeStatus.NO_DATA, self._explain("no usable open-interest bucket at as_of"))
        latest = max([*self.by_end, *self.ambiguous])
        if latest in self.ambiguous:
            raise _Fail(ChangeStatus.INVALID, f"several buckets claim the latest period ending {latest.isoformat()}")
        fresh = assess(as_of=self.as_of, max_age_seconds=self.max_age, latest_event_time=latest,
                       latest_available_at=as_utc(self.by_end[latest].available_at, "available_at"))
        if fresh.status is FreshnessStatus.STALE:
            raise _Fail(ChangeStatus.STALE, self._explain(fresh.reason or "stale"))
        return latest

    def start_for(self, latest: datetime, horizon_seconds: int) -> datetime:
        start = latest - timedelta(seconds=horizon_seconds)
        if start in self.ambiguous:
            raise _Fail(ChangeStatus.INVALID, f"several buckets claim the start period ending {start.isoformat()}")
        if start not in self.by_end:
            raise _Fail(ChangeStatus.INSUFFICIENT_HISTORY, self._explain(
                f"no bucket ending exactly {start.isoformat()} (nothing is interpolated or substituted)"))
        return start

    def oi_change(self, latest: datetime, start: datetime, unit: str) -> tuple[Quantity, ValueChange]:
        old, new = _oi_quantity(self.by_end[start], unit), _oi_quantity(self.by_end[latest], unit)
        if old is None or new is None:
            where, when = ("start", start) if old is None else ("latest", latest)
            raise _Fail(ChangeStatus.MISSING_VALUE, f"the {where} bucket ending {when.isoformat()} exists but has no "
                        f"open-interest value in {unit} (a missing value, not missing history)")
        if old.dimension != new.dimension:
            raise _Fail(ChangeStatus.INVALID, f"open interest changed unit/currency: {old.describe()} -> {new.describe()}")
        return new, _value_change(start, latest, old.value, new.value, "open-interest")


# ------------------------------------------------------------------ public API


def open_interest_changes(buckets: Sequence[Any], okx_period: str, *, as_of: datetime, max_age_seconds: float,
                          unit: str = "coin", horizons: Mapping[str, int] | None = None) -> dict[str, OIChange]:
    """OI change over each horizon for ONE series (one instrument, source and OKX period), as known at
    ``as_of``. No candles, no alignment: any OKX OI period (``OkxSwapAdapter.OI_HISTORY_PERIODS``) works."""
    _check_args(unit, max_age_seconds)
    chosen = _horizons(horizons)
    for b in buckets:
        _require(b, _UNIT_ATTRS[unit], "bucket")
    seconds = OkxSwapAdapter.OI_HISTORY_PERIODS.get(okx_period)
    refusal = None if seconds is not None else _Fail(
        ChangeStatus.UNSUPPORTED,
        f"{okx_period!r} is not an OKX open-interest period; supported: {list(OkxSwapAdapter.OI_HISTORY_PERIODS)}")
    series = _Series(buckets, None if seconds is None else timedelta(seconds=seconds), refusal, as_of, max_age_seconds)
    out: dict[str, OIChange] = {}
    for name, horizon_seconds in chosen.items():
        try:
            latest = series.gate(horizon_seconds)
            quantity, change = series.oi_change(latest, series.start_for(latest, horizon_seconds), unit)
            out[name] = OIChange(name, ChangeStatus.OK, None, unit, quantity.currency, change, dict(series.rejected))
        except _Fail as fail:
            out[name] = OIChange(name, fail.status, fail.reason, unit, rejected=dict(series.rejected))
    return out


def price_oi_analysis(buckets: Sequence[Any], candles: Sequence[Any], okx_period: str, *, as_of: datetime,
                      max_age_seconds: float, unit: str = "coin",
                      horizons: Mapping[str, int] | None = None) -> dict[str, PriceOIResult]:
    """Price (candle close) change vs OI change over matching horizons, paired by ``alignment.align``
    (strict candle alignment: only verified periods, see ``alignment.map_timeframe``)."""
    _check_args(unit, max_age_seconds)
    chosen = _horizons(horizons)
    for b in buckets:
        _require(b, _UNIT_ATTRS[unit], "bucket")
    for c in candles:
        _require(c, ("close",), "candle")
    mapping = map_timeframe(okx_period)
    if mapping.aligned:
        bar, refusal = mapping.candle_timeframe.delta, None
    else:
        bar, refusal = None, _Fail(ChangeStatus(mapping.state.value), mapping.reason or "")
    series = _Series(buckets, bar, refusal, as_of, max_age_seconds)
    pairs: dict[datetime, Any] = {}
    candle_ambiguous: set[datetime] = set()
    if mapping.aligned:
        report = align(buckets, candles, mapping, as_of=series.as_of)
        pairs = {p.time: p.candle for p in report.pairs}
        candle_ambiguous = set(report.ambiguous_candle_ends)
        series.rejected = _rejected(report)

    def candle_at(end: datetime) -> Any:
        if end in candle_ambiguous:
            raise _Fail(ChangeStatus.INVALID, f"conflicting candles end at {end.isoformat()}")
        if end not in pairs:
            raise _Fail(ChangeStatus.INSUFFICIENT_HISTORY, series._explain(f"no final candle ends at {end.isoformat()}"))
        return pairs[end]

    out: dict[str, PriceOIResult] = {}
    for name, horizon_seconds in chosen.items():
        try:
            latest = series.gate(horizon_seconds)
            start = series.start_for(latest, horizon_seconds)
            quantity, oi_change = series.oi_change(latest, start, unit)
            price_change = _value_change(start, latest, _price_of(candle_at(start)), _price_of(candle_at(latest)),
                                         "price")
        except _Fail as fail:
            out[name] = PriceOIResult(name, fail.status, fail.reason, rejected=dict(series.rejected))
            continue
        oi = OIChange(name, ChangeStatus.OK, None, unit, quantity.currency, oi_change, dict(series.rejected))
        combo = _COMBINATIONS.get((price_change.direction, oi_change.direction))
        note = None if combo else "price or open interest is unchanged over the horizon: no combination"
        out[name] = PriceOIResult(name, ChangeStatus.OK, None, oi, price_change, combo, note, dict(series.rejected))
    return out
