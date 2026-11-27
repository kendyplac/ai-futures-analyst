"""ORM models.

Infrastructure tables (Stage 2) and market data (Stage 3).
"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    JSON,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.database.types import UTCDateTime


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
