"""Domain records for derivatives data, with an explicit time model (no lookahead by construction).

Timing
------
* ``event_time``   when the value was measured / the event happened at the exchange (UTC).
* ``period_start`` / ``period_end``  the aggregation interval, for interval records only.
* ``available_at`` from when the value may be used in analysis:
    - point record (snapshot, event): ``event_time`` - the exchange published it then;
    - FINAL interval record: no earlier than ``period_end`` - an interval's value is only known
      once the interval is over (e.g. an OKX 1H bucket labelled 10:00 holds the 10:55 snapshot).
      ``Timing.interval`` only calls a bucket final once it was received at least
      ``finality_grace`` AFTER period_end (AFA_DERIVATIVES_INTERVAL_FINALITY_GRACE_SECONDS): the
      exchange may still update a bucket shortly after its end, and final rows are immutable;
    - PROVISIONAL interval record (interval still open): ``received_at``; such rows are replaced
      by the final value later and are excluded from analysis unless explicitly requested.
* ``received_at``  when this bot received the data (for "what did the bot actually know").
* ``is_final``     False only for provisional interval records.

Invariants (TimingError otherwise): every timestamp is timezone-aware and stored as UTC;
event_time <= available_at <= received_at (+ clock-skew tolerance); intervals have
start < end and event_time inside [start, end].
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar

from app.derivatives.units import ContractSize, Quantity, Unit, UnitError, contracts_to_size_ccy, exact_mul

MAX_CLOCK_SKEW = timedelta(minutes=5)  # tolerated difference between the exchange's and our clock


class TimingError(ValueError):
    """Inconsistent or non-UTC timestamps."""


def finality_grace(settings: Any) -> timedelta:
    """The configured safety margin after period_end before an interval may be final."""
    return timedelta(seconds=settings.derivatives_interval_finality_grace_seconds)


def as_utc(value: datetime, what: str) -> datetime:
    if not isinstance(value, datetime):
        raise TimingError(f"{what} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise TimingError(f"{what} is naive; use a timezone-aware UTC datetime")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Timing:
    event_time: datetime
    available_at: datetime
    received_at: datetime
    is_final: bool = True
    period_start: datetime | None = None
    period_end: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("event_time", "available_at", "received_at", "period_start", "period_end"):
            value = getattr(self, name)
            if value is not None or name in ("event_time", "available_at", "received_at"):
                object.__setattr__(self, name, as_utc(value, name))
        if (self.period_start is None) != (self.period_end is None):
            raise TimingError("period_start and period_end go together")
        if self.is_interval:
            if self.period_start >= self.period_end:
                raise TimingError("period_start must be before period_end")
            if not self.period_start <= self.event_time <= self.period_end:
                raise TimingError("event_time must lie inside the period")
            if self.is_final and self.available_at < self.period_end:
                raise TimingError("a final interval value is not available before the interval ends")
            if not self.is_final and self.available_at != self.received_at:
                raise TimingError("a provisional interval value is available only from received_at")
        elif not self.is_final:
            raise TimingError("only interval records can be provisional")
        if self.available_at < self.event_time:
            raise TimingError("available_at cannot be earlier than event_time")
        if self.event_time > self.received_at + MAX_CLOCK_SKEW:
            raise TimingError("event_time is in the future relative to received_at")
        if self.available_at > self.received_at + MAX_CLOCK_SKEW:
            raise TimingError("available_at cannot be after received_at")

    # ------------------------------------------------------------ constructors

    @classmethod
    def point(cls, event_time: datetime, received_at: datetime) -> "Timing":
        """A point-in-time value (snapshot or event), usable from its event time."""
        return cls(event_time=event_time, available_at=event_time, received_at=received_at)

    @classmethod
    def interval(cls, period_start: datetime, period_end: datetime, received_at: datetime, *,
                 finality_grace: timedelta, event_time: datetime | None = None) -> "Timing":
        """An aggregated interval. Final only once ``received_at >= period_end + finality_grace``
        (then available from period_end); otherwise provisional (available from received_at,
        replaced later) - including right after period_end, while the exchange may still update it.
        ``finality_grace`` is required and > 0: there is no implicit default."""
        if not isinstance(finality_grace, timedelta) or finality_grace <= timedelta(0):
            raise TimingError("finality_grace must be a positive timedelta")
        start, end, recv = as_utc(period_start, "period_start"), as_utc(period_end, "period_end"), \
            as_utc(received_at, "received_at")
        final = recv >= end + finality_grace
        event = as_utc(event_time, "event_time") if event_time is not None else (end if final else max(start, min(recv, end)))
        return cls(event_time=event, available_at=end if final else recv, received_at=recv, is_final=final,
                   period_start=start, period_end=end)

    # ------------------------------------------------------------ derived

    @property
    def is_interval(self) -> bool:
        return self.period_start is not None

    @property
    def period_seconds(self) -> int:
        if not self.is_interval:
            return 0
        return int((self.period_end - self.period_start).total_seconds())

    @property
    def slot_time(self) -> datetime:
        """Dedupe key: the interval start for interval records, the event time otherwise."""
        return self.period_start if self.is_interval else self.event_time

    def columns(self) -> dict[str, Any]:
        return {"slot_time": self.slot_time, "event_time": self.event_time, "period_start": self.period_start,
                "period_end": self.period_end, "period_seconds": self.period_seconds,
                "available_at": self.available_at, "received_at": self.received_at, "is_final": self.is_final}


# ------------------------------------------------------------------ records


def _unit(q: Quantity | None, unit: Unit, what: str, *, optional: bool = False) -> None:
    if q is None:
        if optional:
            return
        raise UnitError(f"{what} is required")
    if not isinstance(q, Quantity) or q.unit is not unit:
        raise UnitError(f"{what} must be {unit.value}, got {q.describe() if isinstance(q, Quantity) else q!r}")


def _text(value: str, what: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ValueError(f"{what} must be a non-empty string of at most {max_len} characters")
    return value


@dataclass(frozen=True, slots=True)
class _Record:
    exchange: str
    symbol: str
    source: str
    timing: Timing

    DATASET: ClassVar[str] = ""

    def _check_base(self) -> None:
        _text(self.exchange, "exchange", 32)
        _text(self.symbol, "symbol", 64)
        _text(self.source, "source", 48)
        if not isinstance(self.timing, Timing):
            raise TimingError("timing must be a Timing")

    def base_columns(self) -> dict[str, Any]:
        return {"exchange": self.exchange, "symbol": self.symbol, "source": self.source, **self.timing.columns()}


class FundingKind(StrEnum):
    SETTLED = "settled"  # the rate actually applied at funding_time (final)
    ESTIMATE = "estimate"  # the current-period rate observed before funding_time


@dataclass(frozen=True, slots=True)
class FundingRateRecord(_Record):
    kind: FundingKind = FundingKind.SETTLED
    funding_time: datetime = field(default=None)  # type: ignore[assignment]
    rate: Quantity = field(default=None)  # type: ignore[assignment]  FRACTION per funding interval
    realized_rate: Quantity | None = None  # FRACTION
    interval_seconds: int | None = None  # length of the funding interval this rate applies to
    method: str | None = None

    DATASET: ClassVar[str] = "funding"

    def __post_init__(self) -> None:
        self._check_base()
        object.__setattr__(self, "kind", FundingKind(self.kind))
        object.__setattr__(self, "funding_time", as_utc(self.funding_time, "funding_time"))
        _unit(self.rate, Unit.FRACTION, "rate")
        _unit(self.realized_rate, Unit.FRACTION, "realized_rate", optional=True)
        if self.interval_seconds is not None and (not isinstance(self.interval_seconds, int) or self.interval_seconds <= 0):
            raise ValueError("interval_seconds must be a positive integer or None")
        if self.timing.is_interval:
            raise TimingError("funding records are point-in-time")
        if self.kind is FundingKind.SETTLED and self.timing.event_time != self.funding_time:
            raise TimingError("a settled funding rate's event_time is its funding_time")
        if self.kind is FundingKind.ESTIMATE and self.timing.event_time > self.funding_time:
            raise TimingError("an estimate is observed before its funding_time")

    def to_row(self) -> dict[str, Any]:
        return {**self.base_columns(), "kind": self.kind.value, "funding_time": self.funding_time,
                "rate": self.rate.value, "realized_rate": self.realized_rate.value if self.realized_rate else None,
                "interval_seconds": self.interval_seconds, "method": self.method}


@dataclass(frozen=True, slots=True)
class OpenInterestRecord(_Record):
    oi_contracts: Quantity | None = None  # CONTRACTS
    oi_coin: Quantity | None = None  # COIN (with its currency)
    oi_usd: Quantity | None = None  # USD_NOTIONAL (with its currency)

    DATASET: ClassVar[str] = "open_interest"

    def __post_init__(self) -> None:
        self._check_base()
        _unit(self.oi_contracts, Unit.CONTRACTS, "oi_contracts", optional=True)
        _unit(self.oi_coin, Unit.COIN, "oi_coin", optional=True)
        _unit(self.oi_usd, Unit.USD_NOTIONAL, "oi_usd", optional=True)
        if self.oi_contracts is None and self.oi_coin is None and self.oi_usd is None:
            raise UnitError("open interest needs at least one value")
        for q in (self.oi_contracts, self.oi_coin, self.oi_usd):
            if q is not None and q.value < 0:
                raise UnitError("open interest cannot be negative")

    def to_row(self) -> dict[str, Any]:
        return {**self.base_columns(),
                "oi_contracts": self.oi_contracts.value if self.oi_contracts else None,
                "oi_coin": self.oi_coin.value if self.oi_coin else None,
                "oi_coin_ccy": self.oi_coin.currency if self.oi_coin else None,
                "oi_usd": self.oi_usd.value if self.oi_usd else None,
                "oi_usd_ccy": self.oi_usd.currency if self.oi_usd else None}


class RatioScope(StrEnum):
    INSTRUMENT = "instrument"
    CURRENCY = "currency"


class LongShortMetric(StrEnum):
    ACCOUNTS = "accounts"  # accounts net long / accounts net short
    TOP_TRADER_ACCOUNTS = "top_trader_accounts"  # the same, top 5 % traders by position value
    TOP_TRADER_POSITIONS = "top_trader_positions"  # long position value / short position value, top 5 %


@dataclass(frozen=True, slots=True)
class LongShortRatioRecord(_Record):
    scope: RatioScope = RatioScope.INSTRUMENT
    metric: LongShortMetric = LongShortMetric.ACCOUNTS
    ratio: Quantity = field(default=None)  # type: ignore[assignment]  RATIO

    DATASET: ClassVar[str] = "long_short"

    def __post_init__(self) -> None:
        self._check_base()
        object.__setattr__(self, "scope", RatioScope(self.scope))
        object.__setattr__(self, "metric", LongShortMetric(self.metric))
        _unit(self.ratio, Unit.RATIO, "ratio")
        if self.ratio.value < 0:
            raise UnitError("a long/short ratio cannot be negative")

    def to_row(self) -> dict[str, Any]:
        return {**self.base_columns(), "scope": self.scope.value, "metric": self.metric.value,
                "ratio": self.ratio.value}


class LiquidatedSide(StrEnum):
    LONG = "long"
    SHORT = "short"


@dataclass(frozen=True, slots=True)
class LiquidationRecord(_Record):
    liquidated_side: LiquidatedSide = LiquidatedSide.LONG
    size: Quantity = field(default=None)  # type: ignore[assignment]  CONTRACTS, as published
    bankruptcy_price: Quantity = field(default=None)  # type: ignore[assignment]  PRICE (not a fill price)
    contract_size: ContractSize | None = None  # when known, the coin size is derived exactly
    pos_side: str | None = None
    order_side: str | None = None
    bankruptcy_loss: Decimal | None = None

    DATASET: ClassVar[str] = "liquidations"

    def __post_init__(self) -> None:
        self._check_base()
        object.__setattr__(self, "liquidated_side", LiquidatedSide(self.liquidated_side))
        _unit(self.size, Unit.CONTRACTS, "size")
        _unit(self.bankruptcy_price, Unit.PRICE, "bankruptcy_price")
        if self.size.value <= 0 or self.bankruptcy_price.value <= 0:
            raise UnitError("liquidation size and price must be > 0")
        if self.timing.is_interval:
            raise TimingError("a liquidation is a point-in-time event")

    @property
    def size_in_contract_ccy(self) -> Quantity | None:
        return contracts_to_size_ccy(self.size, self.contract_size) if self.contract_size else None

    def to_row(self) -> dict[str, Any]:
        converted = self.size_in_contract_ccy
        coin_size = converted if converted is not None and converted.unit is Unit.COIN else None
        return {**self.base_columns(), "liquidated_side": self.liquidated_side.value,
                "pos_side": self.pos_side, "order_side": self.order_side, "size_contracts": self.size.value,
                "contract_value": exact_mul(self.contract_size.value, self.contract_size.multiplier)
                if self.contract_size else None,
                "contract_value_ccy": self.contract_size.currency if self.contract_size else None,
                "size_coin": coin_size.value if coin_size else None,
                "size_coin_ccy": coin_size.currency if coin_size else None,
                "bankruptcy_price": self.bankruptcy_price.value, "price_ccy": self.bankruptcy_price.currency,
                "bankruptcy_loss": self.bankruptcy_loss}


@dataclass(frozen=True, slots=True)
class CoverageInterval:
    """A period during which a collector was really receiving ``dataset`` for ``scope``."""

    exchange: str
    dataset: str
    scope: str
    source: str
    started_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None = None
    end_reason: str | None = None

    def __post_init__(self) -> None:
        for name, n in (("exchange", 32), ("dataset", 32), ("scope", 64), ("source", 48)):
            _text(getattr(self, name), name, n)
        object.__setattr__(self, "started_at", as_utc(self.started_at, "started_at"))
        object.__setattr__(self, "last_seen_at", as_utc(self.last_seen_at, "last_seen_at"))
        if self.ended_at is not None:
            object.__setattr__(self, "ended_at", as_utc(self.ended_at, "ended_at"))
        if self.last_seen_at < self.started_at:
            raise TimingError("last_seen_at cannot be before started_at")
        if self.ended_at is not None and self.ended_at < self.last_seen_at:
            raise TimingError("ended_at cannot be before last_seen_at")

    @property
    def covered_until(self) -> datetime:
        """Closed: ended_at. Open: last_seen_at only - never 'now'."""
        return self.ended_at if self.ended_at is not None else self.last_seen_at

    def to_row(self) -> dict[str, Any]:
        return {"exchange": self.exchange, "dataset": self.dataset, "scope": self.scope, "source": self.source,
                "started_at": self.started_at, "last_seen_at": self.last_seen_at, "ended_at": self.ended_at,
                "end_reason": self.end_reason}
