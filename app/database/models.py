"""ORM models.

Infrastructure tables (Stage 2), market data (Stage 3), stream/scanner state (Stages 4, 6) and the
derivatives foundation (Stage 7.0).
"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    JSON,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.database.types import ExactDecimal, UTCDateTime


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SystemEvent(Base):
    """Operational event log (startup, errors, data gaps). Never store secrets here."""

    __tablename__ = "system_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False, index=True
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)


class MarketCandle(Base):
    """One OHLCV candle from an exchange.

    Prices/volumes are NUMERIC (exact decimals), never floats. ``is_final`` is
    False for provisional (still-forming) candles, which may be overwritten;
    final candles are immutable. The unique constraint doubles as the index for
    the main access path (exchange, symbol, timeframe, time range).
    """

    __tablename__ = "market_candles"
    __table_args__ = (
        UniqueConstraint(
            "exchange", "symbol", "timeframe", "open_time", name="uq_market_candles_series_open_time"
        ),
        CheckConstraint("high >= low", name="high_gte_low"),
        CheckConstraint("volume >= 0", name="volume_non_negative"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    open_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    close_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    open: Mapped[Decimal] = mapped_column(Numeric(30, 10), nullable=False)
    high: Mapped[Decimal] = mapped_column(Numeric(30, 10), nullable=False)
    low: Mapped[Decimal] = mapped_column(Numeric(30, 10), nullable=False)
    close: Mapped[Decimal] = mapped_column(Numeric(30, 10), nullable=False)
    volume: Mapped[Decimal] = mapped_column(Numeric(30, 10), nullable=False)
    quote_volume: Mapped[Decimal | None] = mapped_column(Numeric(30, 10), nullable=True)
    trade_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(UTCDateTime, default=_utcnow, nullable=False)


class StreamSnapshot(Base):
    """Latest status/data snapshot of a running market-data stream (one row per exchange).

    Written by the stream process every few seconds and read by the API, so any
    API worker can report the stream's state. Contains no secrets.
    """

    __tablename__ = "stream_snapshots"

    exchange: Mapped[str] = mapped_column(String(32), primary_key=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class ScannerRun(Base):
    """One market-scanner run: parameters, progress, summary and per-instrument results (JSON).

    Descriptive scan output only - no orders or signals. Old runs may be pruned
    (scanner_keep_runs); market data is never touched by the scanner.
    """

    __tablename__ = "scanner_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # running|completed|cancelled|failed
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    params: Mapped[dict] = mapped_column(JSON, nullable=False)
    progress: Mapped[dict] = mapped_column(JSON, nullable=False)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    results: Mapped[list | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)


# --------------------------------------------------------------------------- derivatives (Stage 7.0)
#
# Time model shared by every derivatives record (see app/derivatives/models.py: Timing):
#   event_time    when the value was measured / the event happened at the exchange
#   period_start  start of the aggregation interval (NULL for point-in-time records)
#   period_end    end of the aggregation interval (NULL for point-in-time records)
#   period_seconds 0 for point-in-time records, else period_end - period_start
#   slot_time     dedupe key: event_time for point records, period_start for interval records
#   available_at  from when the value may be used in analysis (never earlier than event_time;
#                 for a finished interval never earlier than period_end)
#   received_at   when this bot received it
#   is_final      False = provisional (an interval still open at the exchange); may be replaced
# Every number is ExactDecimal with its unit in the column name and, where needed, a currency column.


class _DerivativeColumns:
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(48), nullable=False)
    slot_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    event_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    period_start: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    period_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    is_final: Mapped[bool] = mapped_column(Boolean, nullable=False)


_PERIOD_CHECK = ("(period_seconds = 0 AND period_start IS NULL AND period_end IS NULL) OR "
                 "(period_seconds > 0 AND period_start IS NOT NULL AND period_end IS NOT NULL)")


class DerivativeFundingRate(_DerivativeColumns, Base):
    """Funding rates (fraction per funding interval, NOT percent).

    kind = 'settled' (the rate actually applied at funding_time; final) or 'estimate' (the
    exchange's current-period rate observed at event_time before funding_time).
    """

    __tablename__ = "derivative_funding_rates"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol", "kind", "funding_time", "slot_time",
                         name="uq_derivative_funding_rates_key"),
        Index("ix_derivative_funding_rates_lookup", "exchange", "symbol", "available_at"),
        CheckConstraint("kind IN ('settled', 'estimate')", name="kind_valid"),
        CheckConstraint(_PERIOD_CHECK, name="period_consistent"),
        CheckConstraint("interval_seconds IS NULL OR interval_seconds > 0", name="interval_positive"),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    funding_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    rate: Mapped[Decimal] = mapped_column(ExactDecimal(38, 18), nullable=False)  # fraction
    realized_rate: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)  # fraction
    interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    method: Mapped[str | None] = mapped_column(String(32), nullable=True)


class DerivativeOpenInterest(_DerivativeColumns, Base):
    """Open interest in three separate units: contracts, coin (with its currency) and USD notional
    (with its currency). At least one is present; none is derived from another implicitly."""

    __tablename__ = "derivative_open_interest"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol", "source", "period_seconds", "slot_time",
                         name="uq_derivative_open_interest_key"),
        Index("ix_derivative_open_interest_lookup", "exchange", "symbol", "available_at"),
        CheckConstraint(_PERIOD_CHECK, name="period_consistent"),
        CheckConstraint("oi_contracts IS NOT NULL OR oi_coin IS NOT NULL OR oi_usd IS NOT NULL", name="has_value"),
        CheckConstraint("(oi_coin IS NULL) = (oi_coin_ccy IS NULL)", name="coin_has_ccy"),
        CheckConstraint("(oi_usd IS NULL) = (oi_usd_ccy IS NULL)", name="usd_has_ccy"),
    )

    oi_contracts: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    oi_coin: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    oi_coin_ccy: Mapped[str | None] = mapped_column(String(16), nullable=True)
    oi_usd: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    oi_usd_ccy: Mapped[str | None] = mapped_column(String(8), nullable=True)


class DerivativeLongShortRatio(_DerivativeColumns, Base):
    """Long/short ratios (dimensionless, NOT percent). Different metrics are never mixed:
    'accounts', 'top_trader_accounts', 'top_trader_positions'. scope = 'instrument' (symbol is an
    instrument id) or 'currency' (symbol is a coin, aggregated over its contracts)."""

    __tablename__ = "derivative_long_short_ratios"
    __table_args__ = (
        UniqueConstraint("exchange", "scope", "symbol", "metric", "source", "period_seconds", "slot_time",
                         name="uq_derivative_long_short_ratios_key"),
        Index("ix_derivative_long_short_ratios_lookup", "exchange", "symbol", "metric", "available_at"),
        CheckConstraint("scope IN ('instrument', 'currency')", name="scope_valid"),
        CheckConstraint("metric IN ('accounts', 'top_trader_accounts', 'top_trader_positions')", name="metric_valid"),
        CheckConstraint("ratio >= 0", name="ratio_non_negative"),
        CheckConstraint(_PERIOD_CHECK, name="period_consistent"),
    )

    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    metric: Mapped[str] = mapped_column(String(32), nullable=False)
    ratio: Mapped[Decimal] = mapped_column(ExactDecimal(38, 18), nullable=False)


class DerivativeLiquidation(_DerivativeColumns, Base):
    """One liquidation event as published by the exchange (a sample, possibly incomplete).

    Size is stored in contracts (as published); the coin size only when the contract size was
    known. The price is the bankruptcy price (NOT a fill price). No notional is stored: it would be
    an estimate and is derived explicitly by analytics. The key ignores the source so the same
    event received twice (e.g. WebSocket and REST) is stored once.
    """

    __tablename__ = "derivative_liquidations"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol", "slot_time", "liquidated_side", "size_contracts", "bankruptcy_price",
                         name="uq_derivative_liquidations_key"),
        Index("ix_derivative_liquidations_lookup", "exchange", "symbol", "available_at"),
        CheckConstraint("liquidated_side IN ('long', 'short')", name="side_valid"),
        CheckConstraint("period_seconds = 0 AND period_start IS NULL AND period_end IS NULL", name="point_event"),
        CheckConstraint("size_contracts > 0", name="size_positive"),
        CheckConstraint("bankruptcy_price > 0", name="price_positive"),
        CheckConstraint("(size_coin IS NULL) = (size_coin_ccy IS NULL)", name="coin_has_ccy"),
        CheckConstraint("(contract_value IS NULL) = (contract_value_ccy IS NULL)", name="ctval_has_ccy"),
    )

    liquidated_side: Mapped[str] = mapped_column(String(8), nullable=False)
    pos_side: Mapped[str | None] = mapped_column(String(8), nullable=True)
    order_side: Mapped[str | None] = mapped_column(String(8), nullable=True)
    size_contracts: Mapped[Decimal] = mapped_column(ExactDecimal(38, 18), nullable=False)
    contract_value: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    contract_value_ccy: Mapped[str | None] = mapped_column(String(16), nullable=True)
    size_coin: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    size_coin_ccy: Mapped[str | None] = mapped_column(String(16), nullable=True)
    bankruptcy_price: Mapped[Decimal] = mapped_column(ExactDecimal(38, 18), nullable=False)
    price_ccy: Mapped[str] = mapped_column(String(16), nullable=False)
    bankruptcy_loss: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)


class DerivativeCoverageInterval(Base):
    """When a collector was actually receiving a dataset (e.g. the liquidation stream).

    An open interval (ended_at NULL) covers only up to last_seen_at - never up to "now" - so a
    crashed collector cannot claim coverage it did not have.
    """

    __tablename__ = "derivative_coverage_intervals"
    __table_args__ = (
        UniqueConstraint("exchange", "dataset", "scope", "source", "started_at",
                         name="uq_derivative_coverage_intervals_key"),
        Index("ix_derivative_coverage_intervals_lookup", "exchange", "dataset", "scope", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    dataset: Mapped[str] = mapped_column(String(32), nullable=False)
    scope: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(48), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
