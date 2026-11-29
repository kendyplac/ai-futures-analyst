"""Stage 7.5-A: data contract and point-in-time time alignment for the derivatives overview. Pure: no I/O.

Data states (``DataState``). The same enum is used in two places and ``OK`` means "nothing wrong with
the thing described", which differs by place:

* ``ComponentStatus.state`` - a component's data (funding, open interest, long/short, liquidations,
  price): OK = fresh and complete;
* ``TimeframeMapping.state`` - an OKX bar size vs candles: OK = the mapping is verified and the bars
  line up (``TimeframeMapping.aligned``).

* OK          see above;
* NO_DATA     nothing usable known at as_of (never replaced by 0, a default or an older value);
* STALE       newest value older than the metric's limit (freshness.assess);
* PARTIAL     fresh but incomplete (coverage / missing items);
* UNSUPPORTED the exchange/instrument/period is not offered or its mapping is not verified;
* UNALIGNED   the series exists but its bars do not line up with candles, so a price comparison is
              refused (OKX ``1D`` is UTC+8; candles are UTC). Only for the bar-series components
              (open_interest, long_short).

Timeframe mapping (verified against this repository): OKX ``1H``->``1h``, ``4H``->``4h``,
``1Dutc``->``1d`` (UTC-aligned, OKX ``1D`` is UTC+8-aligned, hence UNALIGNED). Every other period,
``snapshot`` and unknown text is UNSUPPORTED - never guessed.

Alignment rule: a derivative bucket labelled at ``period_start`` is the value of the interval that
ENDS at ``period_end`` (it is not available before; see models.Timing). It is paired with the candle
whose END coincides with ``period_end``, and only if the bucket is exactly one mapped timeframe long
(a 1H bucket is never paired with a 4H candle that merely ends at the same instant). Candles store an
INCLUSIVE ``close_time`` = ``open_time + timeframe - 1 ms`` (okx adapter), so the candle's end is
``close_time + 1 ms`` and must equal ``open_time + timeframe``; the pair is never made through
``open_time`` (that candle is the one that starts when the bucket ends).

Point-in-time rules (``align``): a bucket is used only if it is final and ``available_at <= as_of``;
a candle only if it is final, internally consistent and its end (hence ``close_time``) is
``<= as_of``. Nothing is interpolated, forward-filled or shifted: a bucket without an exactly matching
candle is reported as unmatched.

Whose knowledge time? Buckets are judged by ``available_at`` (market knowledge, the repository's
AVAILABLE semantics); ``received_at`` is NOT checked here - callers wanting "what the bot had" read the
buckets with ``Knowledge.RECEIVED``. Candles are judged by MARKET time (end / close_time <= as_of, final);
``MarketCandle.ingested_at`` is not consulted, exactly like ``technical_analysis.series.build_series``.
A candle backfilled after a historical ``as_of`` is therefore used for it: the result is "what the
market had closed by as_of", not "what this bot had stored". Existing repository semantics are unchanged.

Duplicates are never resolved by input order: candles identical in every value field are merged;
conflicting candles, and any two buckets with the same ``period_end``, make that instant AMBIGUOUS -
nothing is paired for it and it is reported.

Missing required attributes on a row fail closed (ValueError naming the attribute).
"""

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from app.derivatives.freshness import Freshness, FreshnessStatus
from app.derivatives.models import as_utc
from app.market_data.timeframes import Timeframe

CONTRACT_VERSION = 1
COMPONENTS = ("funding", "open_interest", "long_short", "liquidations", "price")
UNALIGNABLE_COMPONENTS = ("open_interest", "long_short")  # bar series that may be UNALIGNED with candles
HORIZONS: dict[str, int] = {"1h": 3600, "4h": 4 * 3600, "24h": 24 * 3600}  # approved Stage 7.5 horizons (seconds)
# Top-level keys of the overview payload (``horizon_views.overview_view``, Stage 7.5-C.3); the contract is stable.
OVERVIEW_KEYS = ("contract_version", "exchange", "symbol", "as_of", "components", "price_alignment",
                 "horizons", "data_quality", "limitations", "meaning")
_ONE_MS = timedelta(milliseconds=1)
_CANDLE_VALUE_FIELDS = ("open_time", "close_time", "open", "high", "low", "close", "volume")


class DataState(StrEnum):
    OK = "OK"
    NO_DATA = "NO_DATA"
    STALE = "STALE"
    PARTIAL = "PARTIAL"
    UNSUPPORTED = "UNSUPPORTED"
    UNALIGNED = "UNALIGNED"


_FROM_FRESHNESS = {FreshnessStatus.OK: DataState.OK, FreshnessStatus.STALE: DataState.STALE,
                   FreshnessStatus.PARTIAL: DataState.PARTIAL, FreshnessStatus.NO_DATA: DataState.NO_DATA,
                   FreshnessStatus.UNSUPPORTED: DataState.UNSUPPORTED}


def state_from_freshness(fresh: Freshness) -> DataState:
    """The existing freshness status of a metric, unchanged, as a data state."""
    return _FROM_FRESHNESS[fresh.status]


@dataclass(frozen=True, slots=True)
class ComponentStatus:
    """Status of one overview component. Invariants (ValueError otherwise):

    * NO_DATA: no latest_event_time and no age (age is never 0 for missing data);
    * OK / STALE / PARTIAL: latest_event_time (timezone-aware) and age_seconds are required;
    * age_seconds, when given, is finite and >= 0; latest_event_time is normalised to UTC;
    * every state except OK carries a reason;
    * UNALIGNED only for the bar-series components (open_interest, long_short).
    """

    name: str
    state: DataState
    reason: str | None = None
    latest_event_time: datetime | None = None
    age_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.name not in COMPONENTS:
            raise ValueError(f"unknown component {self.name!r}; known: {list(COMPONENTS)}")
        state = DataState(self.state)
        object.__setattr__(self, "state", state)
        if self.latest_event_time is not None:
            object.__setattr__(self, "latest_event_time", as_utc(self.latest_event_time, "latest_event_time"))
        age = self.age_seconds
        if age is not None and (isinstance(age, bool) or not isinstance(age, (int, float))
                                or not math.isfinite(age) or age < 0):
            raise ValueError(f"age_seconds must be a finite number >= 0, got {age!r}")
        if state is DataState.NO_DATA and (age is not None or self.latest_event_time is not None):
            raise ValueError("NO_DATA has no latest value and no age")
        if state in (DataState.OK, DataState.STALE, DataState.PARTIAL) and (
                age is None or self.latest_event_time is None):
            raise ValueError(f"{state.value} needs latest_event_time and age_seconds")
        if state is not DataState.OK and not (isinstance(self.reason, str) and self.reason.strip()):
            raise ValueError(f"{state.value} needs a reason")
        if state is DataState.UNALIGNED and self.name not in UNALIGNABLE_COMPONENTS:
            raise ValueError(f"UNALIGNED applies to {list(UNALIGNABLE_COMPONENTS)}, not {self.name!r}")

    @classmethod
    def from_freshness(cls, name: str, fresh: Freshness) -> "ComponentStatus":
        return cls(name, state_from_freshness(fresh), fresh.reason, fresh.latest_event_time, fresh.age_seconds)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "state": self.state.value, "reason": self.reason,
                "latest_event_time": self.latest_event_time, "age_seconds": self.age_seconds}


# ------------------------------------------------------------------ timeframe mapping


@dataclass(frozen=True, slots=True)
class TimeframeMapping:
    okx_period: str
    state: DataState  # OK = verified and aligned (NOT "fresh"); UNALIGNED or UNSUPPORTED otherwise
    candle_timeframe: Timeframe | None
    reason: str | None = None

    @property
    def aligned(self) -> bool:
        return self.state is DataState.OK

    def as_dict(self) -> dict[str, Any]:
        return {"okx_period": self.okx_period, "state": self.state.value,
                "candle_timeframe": self.candle_timeframe.value if self.candle_timeframe else None,
                "reason": self.reason}


_ALIGNED = {"1H": Timeframe.H1, "4H": Timeframe.H4, "1Dutc": Timeframe.D1}
_UNALIGNED = {"1D": "OKX 1D bars are aligned to UTC+8; candles are UTC-aligned: a price comparison would be "
                    "off by 8 hours. Use 1Dutc."}


def map_timeframe(okx_period: str) -> TimeframeMapping:
    """OKX derivatives bar size -> candle timeframe. Exact, case-sensitive match only (``1h`` is not
    OKX's ``1H``); anything not listed above is UNSUPPORTED."""
    if okx_period in _ALIGNED:
        return TimeframeMapping(okx_period, DataState.OK, _ALIGNED[okx_period])
    if okx_period in _UNALIGNED:
        return TimeframeMapping(okx_period, DataState.UNALIGNED, None, _UNALIGNED[okx_period])
    return TimeframeMapping(okx_period, DataState.UNSUPPORTED, None,
                            f"{okx_period!r} has no verified candle mapping; supported: {sorted(_ALIGNED)}")


# ------------------------------------------------------------------ alignment


@dataclass(frozen=True, slots=True)
class AlignedPair:
    bucket: Any  # the derivative row (period_end, available_at, ...)
    candle: Any  # the candle row whose end equals bucket.period_end
    time: datetime  # the shared instant: bucket.period_end == candle end


@dataclass(slots=True)
class AlignmentReport:
    pairs: list[AlignedPair] = field(default_factory=list)
    unmatched_buckets: list[datetime] = field(default_factory=list)  # period_end without a candle
    # buckets
    buckets_not_interval: int = 0  # no period_start/period_end (a point record): cannot be aligned
    buckets_wrong_length: int = 0  # period_end - period_start != the mapped timeframe: never paired
    buckets_not_final: int = 0
    buckets_not_available: int = 0  # available_at (or period_end) after as_of: not used
    buckets_duplicate: int = 0  # buckets sharing a period_end with another usable bucket (ALL of them)
    ambiguous_bucket_ends: list[datetime] = field(default_factory=list)
    buckets_ambiguous_candle: int = 0  # usable bucket whose candle instant is ambiguous: not paired
    # candles
    candles_not_final: int = 0
    candles_after_as_of: int = 0  # end (hence close_time) after as_of: not used
    candles_inconsistent: int = 0  # close_time != open_time + timeframe - 1 ms: not used
    candles_duplicate: int = 0  # redundant copies identical in every value field (merged)
    candles_conflicting: int = 0  # candles sharing an end but differing in values (ALL of them, none used)
    ambiguous_candle_ends: list[datetime] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"pairs": len(self.pairs), "unmatched_buckets": self.unmatched_buckets,
                "buckets_not_interval": self.buckets_not_interval, "buckets_wrong_length": self.buckets_wrong_length,
                "buckets_not_final": self.buckets_not_final, "buckets_not_available": self.buckets_not_available,
                "buckets_duplicate": self.buckets_duplicate, "ambiguous_bucket_ends": self.ambiguous_bucket_ends,
                "buckets_ambiguous_candle": self.buckets_ambiguous_candle,
                "candles_not_final": self.candles_not_final, "candles_after_as_of": self.candles_after_as_of,
                "candles_inconsistent": self.candles_inconsistent, "candles_duplicate": self.candles_duplicate,
                "candles_conflicting": self.candles_conflicting, "ambiguous_candle_ends": self.ambiguous_candle_ends}


def _require(row: Any, names: tuple[str, ...], kind: str) -> None:
    """Fail closed: a row without a required attribute is a programming error, never 'assume a default'."""
    missing = [n for n in names if not hasattr(row, n)]
    if missing:
        raise ValueError(f"{kind} row {type(row).__name__} lacks required attribute(s) {missing}")


def candle_end(candle: Any, timeframe: Timeframe) -> datetime | None:
    """Exclusive end of a candle (``close_time + 1 ms``), or None if close_time is not exactly
    ``open_time + timeframe - 1 ms`` (a malformed or misaligned candle is never repaired)."""
    open_time, close_time = as_utc(candle.open_time, "open_time"), as_utc(candle.close_time, "close_time")
    end = open_time + timeframe.delta
    return end if close_time == end - _ONE_MS else None


def _candle_values(candle: Any) -> tuple:
    return tuple(as_utc(getattr(candle, f), f) if f.endswith("_time") else getattr(candle, f, None)
                 for f in _CANDLE_VALUE_FIELDS)


def select_buckets(buckets: Sequence[Any], bar: timedelta, as_of: datetime,
                   report: AlignmentReport) -> dict[datetime, list[Any]]:
    """The buckets usable at ``as_of`` (interval, exactly ``bar`` long, final, available, ended), grouped by
    ``period_end``; every rejected bucket is counted in ``report`` (buckets_not_interval / _wrong_length /
    _not_final / _not_available; duplicates are the caller's business: a group may hold several rows).
    Shared by ``align`` and the open-interest analytics so both apply the same point-in-time rules.
    ``as_of`` must be timezone-aware (naive: TimingError) and is normalised to UTC; ``bar`` is any positive
    timedelta, so it is independent of candle timeframes. A row without a required attribute: ValueError."""
    if not isinstance(bar, timedelta) or bar <= timedelta(0):
        raise ValueError("bar must be a positive timedelta")
    as_of = as_utc(as_of, "as_of")
    usable: dict[datetime, list[Any]] = defaultdict(list)
    for b in buckets:
        _require(b, ("period_start", "period_end", "available_at", "is_final"), "bucket")
        if b.period_start is None or b.period_end is None:
            report.buckets_not_interval += 1
            continue
        start, end = as_utc(b.period_start, "period_start"), as_utc(b.period_end, "period_end")
        if end - start != bar:
            report.buckets_wrong_length += 1
        elif not b.is_final:
            report.buckets_not_final += 1
        elif as_utc(b.available_at, "available_at") > as_of or end > as_of:
            report.buckets_not_available += 1
        else:
            usable[end].append(b)
    return dict(usable)


def align(buckets: Sequence[Any], candles: Sequence[Any], mapping: TimeframeMapping, *,
          as_of: datetime) -> AlignmentReport:
    """Pair final derivative buckets with the candle that ENDS when the bucket ends, as known at ``as_of``.

    ``buckets``: rows with ``period_start``, ``period_end``, ``available_at``, ``is_final``;
    ``candles``: rows with ``open_time``, ``close_time``, ``is_final``. A missing attribute raises
    ValueError. Only an aligned mapping may be used (otherwise ValueError: refusing is the contract, not
    an empty result). The outcome does not depend on the input order; ``pairs`` are ordered by time and
    each candle and each bucket appears at most once.
    """
    if not mapping.aligned:
        raise ValueError(f"cannot align {mapping.okx_period!r}: {mapping.state.value} - {mapping.reason}")
    as_of = as_utc(as_of, "as_of")
    tf = mapping.candle_timeframe
    report = AlignmentReport()

    # candles: usable ones grouped by their end instant
    usable_candles: dict[datetime, list[Any]] = defaultdict(list)
    for c in candles:
        _require(c, ("open_time", "close_time", "is_final"), "candle")
        end = candle_end(c, tf)
        if end is None:
            report.candles_inconsistent += 1
        elif not c.is_final:
            report.candles_not_final += 1
        elif end > as_of:  # stricter than close_time > as_of (close_time = end - 1 ms), which it implies
            report.candles_after_as_of += 1
        else:
            usable_candles[end].append(c)
    by_end: dict[datetime, Any] = {}
    ambiguous_candles: set[datetime] = set()
    for end, group in usable_candles.items():
        if len({_candle_values(c) for c in group}) == 1:
            by_end[end] = group[0]  # identical in every value field: which copy is irrelevant
            report.candles_duplicate += len(group) - 1
        else:
            ambiguous_candles.add(end)
            report.candles_conflicting += len(group)
    report.ambiguous_candle_ends = sorted(ambiguous_candles)

    usable_buckets = select_buckets(buckets, tf.delta, as_of, report)

    for end in sorted(usable_buckets):
        group = usable_buckets[end]
        if len(group) > 1:  # one row per slot is the series' key: a repeat cannot be told apart, so none is used
            report.buckets_duplicate += len(group)
            report.ambiguous_bucket_ends.append(end)
        elif end in ambiguous_candles:
            report.buckets_ambiguous_candle += 1
        elif end in by_end:
            report.pairs.append(AlignedPair(group[0], by_end[end], end))
        else:
            report.unmatched_buckets.append(end)
    return report
