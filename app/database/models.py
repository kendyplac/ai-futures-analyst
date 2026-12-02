"""ORM models.

Infrastructure tables (Stage 2), market data (Stage 3), stream/scanner state (Stages 4, 6), the
derivatives foundation (Stage 7.0), news (Stage 8), the macro calendar (Stage 9), the AI analyst (Stage 10) and signals (Stage 11).
"""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    Integer,
    Numeric,
    SmallInteger,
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


# --------------------------------------------------------------------------- news (Stage 8)
#
# Knowledge time is the time THIS bot saw something (no source can be verified to have published at its
# stated time): an item is known from first_seen_at, a revision from seen_at, an analysis from analyzed_at.
# published_at is the source's own claim, kept as a fact; effective_at is the time used for windows and
# freshness (published_at, never later than first_seen_at; first_seen_at when published_at is missing or
# lies in the future). Only titles, short feed summaries, URLs and provenance are stored - no article text.

_ID = BigInteger().with_variant(Integer, "sqlite")


class NewsStory(Base):
    """A group of items that report the same release (the same normalised title within the story window)."""

    __tablename__ = "news_stories"
    __table_args__ = (Index("ix_news_stories_fingerprint", "title_fingerprint", "first_effective_at"),)

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    title_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    first_effective_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class NewsItem(Base):
    """One item of one source, identified by the source's own id (or a stable substitute, see sources.py)."""

    __tablename__ = "news_items"
    __table_args__ = (
        UniqueConstraint("source", "source_item_id", name="uq_news_items_key"),
        Index("ix_news_items_first_seen", "first_seen_at", "id"),
        Index("ix_news_items_effective", "effective_at", "id"),
        Index("ix_news_items_url_hash", "url_hash"),
        CheckConstraint("timestamp_quality IN ('source', 'missing', 'future')", name="timestamp_quality_valid"),
        CheckConstraint("current_revision >= 1", name="revision_positive"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    source: Mapped[str] = mapped_column(String(48), nullable=False)
    publisher: Mapped[str] = mapped_column(String(32), nullable=False)
    source_item_id: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    title_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    story_id: Mapped[int] = mapped_column(_ID, ForeignKey("news_stories.id"), nullable=False, index=True)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)  # the source's claim
    effective_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    timestamp_quality: Mapped[str] = mapped_column(String(16), nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    source_tags: Mapped[dict] = mapped_column(JSON, nullable=False)


class NewsItemRevision(Base):
    """One version of an item's title and summary. A changed text adds a revision; nothing is overwritten."""

    __tablename__ = "news_item_revisions"
    __table_args__ = (
        UniqueConstraint("item_id", "revision", name="uq_news_item_revisions_key"),
        Index("ix_news_item_revisions_seen", "item_id", "seen_at"),
        CheckConstraint("analysis_status IN ('pending', 'done', 'failed')", name="analysis_status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    item_id: Mapped[int] = mapped_column(_ID, ForeignKey("news_items.id"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)  # short feed summary only (capped), never the article
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    source_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    analysis_status: Mapped[str] = mapped_column(String(16), nullable=False)
    analysis_error: Mapped[str | None] = mapped_column(String(200), nullable=True)


class NewsAnalysis(Base):
    """The deterministic rule-based analysis of one revision under one rules version (scores 0-100)."""

    __tablename__ = "news_analyses"
    __table_args__ = (
        UniqueConstraint("revision_id", "rules_version", name="uq_news_analyses_key"),
        Index("ix_news_analyses_category", "category"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    revision_id: Mapped[int] = mapped_column(_ID, ForeignKey("news_item_revisions.id"), nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    analyzed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    category_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_strength: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    credibility: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    base_impact: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    confidence: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    relevance: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    market_wide: Mapped[bool] = mapped_column(Boolean, nullable=False)
    market_relevance: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    evidence: Mapped[list] = mapped_column(JSON, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)


class NewsItemSymbol(Base):
    """A currency named by one analysed revision, how it was matched, and its rule-based direction."""

    __tablename__ = "news_item_symbols"
    __table_args__ = (
        UniqueConstraint("analysis_id", "currency", name="uq_news_item_symbols_key"),
        Index("ix_news_item_symbols_currency", "currency"),
        CheckConstraint("direction IN ('bullish', 'bearish', 'neutral', 'mixed', 'unknown')", name="direction_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(_ID, ForeignKey("news_analyses.id"), nullable=False)
    currency: Mapped[str] = mapped_column(String(20), nullable=False)
    match_type: Mapped[str] = mapped_column(String(24), nullable=False)
    location: Mapped[str] = mapped_column(String(8), nullable=False)
    matched_text: Mapped[str] = mapped_column(String(64), nullable=False)
    relevance: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    confidence: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    direction_basis: Mapped[str | None] = mapped_column(String(300), nullable=True)
    direction_confidence: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)


class NewsSourceState(Base):
    """Collection state of one source: conditional-GET validators, last outcome, failures and back-off."""

    __tablename__ = "news_source_state"

    source: Mapped[str] = mapped_column(String(48), primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False)
    backoff_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_items_seen: Mapped[int | None] = mapped_column(Integer, nullable=True)


# --------------------------------------------------------------------------- macro calendar (Stage 9)
#
# Knowledge time, as for news, is when THIS bot saw something: an event is known from first_seen_at, a revision
# (schedule, values, listing) from its seen_at, a classification from its analyzed_at. One event per
# event_key (country | normalised name | local date | ordinal) whatever source reported it, so sources cannot
# create duplicates; every revision names the source that changed it.


class MacroEvent(Base):
    """One scheduled macro event (a release, a meeting, a speech) identified source-independently."""

    __tablename__ = "macro_events"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_macro_events_key"),
        Index("ix_macro_events_first_seen", "first_seen_at", "id"),
        CheckConstraint("current_revision >= 1", name="revision_positive"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)  # normalised name at first sight
    country: Mapped[str] = mapped_column(String(8), nullable=False)
    source: Mapped[str] = mapped_column(String(48), nullable=False)  # the source that first listed it
    original_timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    local_date: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD in original_timezone
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    source_meta: Mapped[dict] = mapped_column(JSON, nullable=False)  # e.g. the source's event type, at first sight


class MacroEventRevision(Base):
    """One version of an event's schedule, listing and values. A change adds a revision; nothing is overwritten."""

    __tablename__ = "macro_event_revisions"
    __table_args__ = (
        UniqueConstraint("event_id", "revision", name="uq_macro_event_revisions_key"),
        Index("ix_macro_event_revisions_seen", "event_id", "seen_at"),
        Index("ix_macro_event_revisions_scheduled", "scheduled_at"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    event_id: Mapped[int] = mapped_column(_ID, ForeignKey("macro_events.id"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    changed_by: Mapped[str] = mapped_column(String(48), nullable=False)  # source of this revision
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    location: Mapped[str] = mapped_column(Text, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)  # UTC (local midnight if no time)
    scheduled_local: Mapped[str] = mapped_column(String(32), nullable=False)  # ISO local time with offset
    time_known: Mapped[bool] = mapped_column(Boolean, nullable=False)
    listed: Mapped[bool] = mapped_column(Boolean, nullable=False)  # False: no longer listed before it took place
    source_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # "cancelled" / "postponed" text
    forecast: Mapped[str | None] = mapped_column(String(64), nullable=True)
    previous: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actual: Mapped[str | None] = mapped_column(String(64), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    change_bp: Mapped[int | None] = mapped_column(Integer, nullable=True)
    values_source: Mapped[str | None] = mapped_column(String(48), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class MacroEventAnalysis(Base):
    """The deterministic classification of one event under one rules version (category, importance, relevance)."""

    __tablename__ = "macro_event_analyses"
    __table_args__ = (
        UniqueConstraint("event_id", "rules_version", name="uq_macro_event_analyses_key"),
        Index("ix_macro_event_analyses_category", "category"),
        CheckConstraint("importance IN ('low', 'medium', 'high', 'critical')", name="importance_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    event_id: Mapped[int] = mapped_column(_ID, ForeignKey("macro_events.id"), nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    analyzed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    canonical_name: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    importance: Mapped[str] = mapped_column(String(16), nullable=False)
    btc_relevance: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    evidence: Mapped[list] = mapped_column(JSON, nullable=False)


class MacroSourceState(Base):
    """Collection state of one macro source: conditional-GET validators, last outcome, failures and back-off."""

    __tablename__ = "macro_source_state"

    source: Mapped[str] = mapped_column(String(48), primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False)
    backoff_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    etag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_items_seen: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ------------------------------------------------------------------ AI analyst (Stage 10)
class AiRun(Base):
    """One request to the language model (an attempt that reached the provider or failed on the way): what was
    asked (kind, model, prompt version, input hash and size), what came back (status, served model, stop reason)
    and what it cost (tokens, estimated cost in micro-USD). The basis of the daily budgets."""

    __tablename__ = "ai_runs"
    __table_args__ = (
        Index("ix_ai_runs_started", "started_at"),
        Index("ix_ai_runs_kind_started", "kind", "started_at"),
        CheckConstraint("kind IN ('news_classification', 'commentary')", name="kind_valid"),
        CheckConstraint("status IN ('ok', 'invalid_output', 'rejected', 'refused', 'truncated', 'api_error')",
                        name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    subject: Mapped[str] = mapped_column(String(120), nullable=False)  # "news_revision:123", "okx:BTC-USDT-SWAP"
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model_requested: Mapped[str] = mapped_column(String(64), nullable=False)
    model_served: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    input_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    finished_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    error_category: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(200), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    refusal_category: Mapped[str | None] = mapped_column(String(48), nullable=True)
    fallback_used: Mapped[bool] = mapped_column(Boolean, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)  # null: the provider reported none
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_creation_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_cost_micro_usd: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_basis: Mapped[str | None] = mapped_column(String(160), nullable=True)


class AiNewsClassification(Base):
    """The validated LLM classification of one news revision (Stage 8), known from ``created_at``. Rejected or
    failed outputs are not stored here (their run says why)."""

    __tablename__ = "ai_news_classifications"
    __table_args__ = (
        UniqueConstraint("revision_id", "prompt_version", "model", name="uq_ai_news_classifications_key"),
        Index("ix_ai_news_classifications_created", "created_at", "id"),
        CheckConstraint("status IN ('valid', 'partial')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("ai_runs.id"), nullable=False)
    item_id: Mapped[int] = mapped_column(_ID, ForeignKey("news_items.id"), nullable=False)
    revision_id: Mapped[int] = mapped_column(_ID, ForeignKey("news_item_revisions.id"), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    importance: Mapped[str] = mapped_column(String(16), nullable=False)
    market_wide: Mapped[bool] = mapped_column(Boolean, nullable=False)
    confidence: Mapped[str] = mapped_column(String(8), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    assets: Mapped[list] = mapped_column(JSON, nullable=False)
    violations: Mapped[list] = mapped_column(JSON, nullable=False)


class AiCommentary(Base):
    """Validated LLM commentary on one instrument from the point-in-time inputs at ``input_as_of``, known from
    ``created_at``. The exact inputs are stored with it."""

    __tablename__ = "ai_commentaries"
    __table_args__ = (
        Index("ix_ai_commentaries_symbol_created", "exchange", "symbol", "created_at", "id"),
        CheckConstraint("status IN ('valid', 'partial')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("ai_runs.id"), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    input_as_of: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    input_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    output: Mapped[dict] = mapped_column(JSON, nullable=False)
    violations: Mapped[list] = mapped_column(JSON, nullable=False)
    system_data_gaps: Mapped[list] = mapped_column(JSON, nullable=False)


# ------------------------------------------------------------------ signals (Stage 11)
class Signal(Base):
    """One explainable LONG / SHORT / NO TRADE reading of one instrument at ``as_of``, computed at ``created_at``.
    Immutable: the exact input snapshot, the parameters and the rules version it was computed with are stored with
    it, so it can be re-computed and verified; later rule changes never alter it. Analysis only."""

    __tablename__ = "signals"
    __table_args__ = (
        Index("ix_signals_instrument_as_of", "exchange", "symbol", "timeframe", "as_of", "id"),
        Index("ix_signals_created", "created_at", "id"),
        CheckConstraint("decision IN ('LONG', 'SHORT', 'NO_TRADE')", name="decision_valid"),
        CheckConstraint("score IS NULL OR (score >= -100 AND score <= 100)", name="score_range"),
        CheckConstraint("quality >= 0 AND quality <= 100", name="quality_range"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    score: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)  # null: no directional input
    quality: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)


class RiskAssessment(Base):
    """One risk assessment (Stage 12.5) of one stored signal at ``as_of``, computed at ``created_at``: the proposed
    stop, mathematical targets, the reward/risk after assumed fees, the vetoes and - only with explicitly supplied
    account inputs - a position size. Append-only and immutable: the input snapshot, the parameters and the rules
    version are stored with it, so it can be re-computed and verified. The signal row is never modified. Analysis
    only: nothing is traded."""

    __tablename__ = "risk_assessments"
    __table_args__ = (
        Index("ix_risk_assessments_signal", "signal_id", "id"),
        Index("ix_risk_assessments_instrument_as_of", "exchange", "symbol", "timeframe", "as_of", "id"),
        Index("ix_risk_assessments_created", "created_at", "id"),
        CheckConstraint("decision IN ('APPROVED', 'REDUCED', 'REJECTED', 'NO_TRADE')", name="decision_valid"),
        CheckConstraint("signal_decision IN ('LONG', 'SHORT', 'NO_TRADE')", name="signal_decision_valid"),
        CheckConstraint("direction IS NULL OR direction IN ('LONG', 'SHORT')", name="direction_valid"),
        CheckConstraint("as_of >= signal_as_of", name="assessed_after_signal"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    signal_id: Mapped[int] = mapped_column(_ID, ForeignKey("signals.id"), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    signal_decision: Mapped[str] = mapped_column(String(16), nullable=False)
    direction: Mapped[str | None] = mapped_column(String(8), nullable=True)  # null: the signal has no direction
    as_of: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)  # the assessment time
    signal_as_of: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    entry_reference: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    stop_loss: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    stop_distance: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    take_profits: Mapped[list] = mapped_column(JSON, nullable=False)  # name, ratio, price, reward/risk (+ after fees)
    # as explicitly supplied; SQL NULL (not JSON 'null') when nothing was supplied
    sizing_inputs: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    sizing: Mapped[dict] = mapped_column(JSON, nullable=False)
    quantity: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)  # base-asset units
    notional: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    leverage: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)  # as supplied
    margin_estimate: Mapped[Decimal | None] = mapped_column(ExactDecimal(38, 18), nullable=True)
    block_reasons: Mapped[list] = mapped_column(JSON, nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)


class BacktestRun(Base):
    """One historical backtest (Stage 13): its configuration, the rule versions and parameters, a fingerprint of the
    stored data it read, and - once completed - its results and a hash over everything. A completed run is never
    modified. Hypothetical simulation only: nothing was traded."""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        Index("ix_backtest_runs_created", "created_at", "id"),
        CheckConstraint("status IN ('running', 'completed', 'failed', 'interrupted')", name="status_valid"),
        CheckConstraint("start_at < end_at", name="period_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(32), nullable=False)
    start_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    symbols: Mapped[list] = mapped_column(JSON, nullable=False)
    timeframes: Mapped[list] = mapped_column(JSON, nullable=False)
    config: Mapped[dict] = mapped_column(JSON, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    rules_versions: Mapped[dict] = mapped_column(JSON, nullable=False)
    parameters: Mapped[dict] = mapped_column(JSON, nullable=False)
    data_fingerprint: Mapped[dict] = mapped_column(JSON, nullable=False)
    decisions_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trades_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    run_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class BacktestDecision(Base):
    """One replayed decision of a backtest: the production signal and risk results at that time (compact) and the
    counterfactual outcome of its levels. Never a production signal."""

    __tablename__ = "backtest_decisions"
    __table_args__ = (
        Index("ix_backtest_decisions_run_seq", "run_id", "seq"),
        Index("ix_backtest_decisions_run_instrument", "run_id", "symbol", "timeframe", "decision_time"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("backtest_runs.id"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    decision_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    segment: Mapped[str] = mapped_column(String(16), nullable=False)
    signal_decision: Mapped[str] = mapped_column(String(16), nullable=False)
    risk_decision: Mapped[str] = mapped_column(String(16), nullable=False)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)


class BacktestTrade(Base):
    """One simulated (hypothetical) trade of a backtest in one cost scenario and segment."""

    __tablename__ = "backtest_trades"
    __table_args__ = (
        Index("ix_backtest_trades_run_scenario", "run_id", "scenario", "segment", "seq"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("backtest_runs.id"), nullable=False)
    scenario: Mapped[str] = mapped_column(String(24), nullable=False)
    segment: Mapped[str] = mapped_column(String(16), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    entry_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    exit_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    exit_reason: Mapped[str] = mapped_column(String(16), nullable=False)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)


class CollectionRun(Base):
    """One planned historical collection (Stage 13.5): the plan (dataset x symbol x series x window), the limits it
    was validated against, and per-item progress so an interrupted run can be resumed. Fetching is done by the
    existing collectors (pagination, rate limits, retries, idempotent saves); this row only tracks it. A completed
    run is never modified."""

    __tablename__ = "collection_runs"
    __table_args__ = (
        Index("ix_collection_runs_created", "created_at", "id"),
        CheckConstraint("status IN ('running', 'completed', 'partial', 'failed', 'interrupted')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    plan: Mapped[list] = mapped_column(JSON, nullable=False)
    limits: Mapped[dict] = mapped_column(JSON, nullable=False)
    progress: Mapped[list] = mapped_column(JSON, nullable=False)
    source: Mapped[dict] = mapped_column(JSON, nullable=False)


class ResearchExperiment(Base):
    """One pre-registered filter experiment (Stage 13.5) on a stored backtest run: hypothesis, the fixed filter
    parameters (rule set ``research-filters-1``), the protocol, results on the training and validation segments
    and the verdict. Out-of-sample results exist only for a frozen candidate on data after its freeze. Append-only."""

    __tablename__ = "research_experiments"
    __table_args__ = (
        Index("ix_research_experiments_run", "run_id", "id"),
        CheckConstraint("status IN ('baseline', 'rejected_training', 'rejected_validation', 'insufficient_data', "
                        "'not_applicable', 'candidate_frozen')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("backtest_runs.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    rules_version: Mapped[str] = mapped_column(String(32), nullable=False)
    key: Mapped[str] = mapped_column(String(48), nullable=False)
    hypothesis: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict] = mapped_column(JSON, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    results: Mapped[dict] = mapped_column(JSON, nullable=False)
    result_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    frozen_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class StrategyVersion(Base):
    """One versioned strategy configuration (Stage 14): every rule version and parameter, the portfolio, cost and
    execution assumptions, materialized ONCE and hashed. Immutable: the repository has no update path; any change
    is a new version. ``status`` separates the baseline, experimental candidates, frozen forward-testing candidates
    and (never set automatically) validated strategies."""

    __tablename__ = "strategy_versions"
    __table_args__ = (
        UniqueConstraint("version", name="uq_strategy_versions_version"),
        CheckConstraint("status IN ('baseline', 'experimental', 'frozen_forward', 'validated', 'retired')",
                        name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    version: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    designation: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict] = mapped_column(JSON, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class ForwardRun(Base):
    """One forward (paper) evaluation period of ONE strategy version (Stage 14). Decisions exist only for bar closes
    after ``started_at``. A stopped or invalidated run is final; a changed strategy is a new version and a new run."""

    __tablename__ = "forward_runs"
    __table_args__ = (
        Index("ix_forward_runs_status", "status", "id"),
        CheckConstraint("status IN ('active', 'stopped', 'invalidated')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    strategy_version_id: Mapped[int] = mapped_column(_ID, ForeignKey("strategy_versions.id"), nullable=False)
    version: Mapped[str] = mapped_column(String(48), nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    stopped_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_tick_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class ForwardDecision(Base):
    """One forward decision at a bar close (Stage 14), evaluated with only the data known at that time: the signal,
    the risk assessment, the levels, cost estimates, data freshness and a snapshot hash. NO_TRADE rows carry their
    reasons. Append-only: one row per run, instrument and bar close, never updated."""

    __tablename__ = "forward_decisions"
    __table_args__ = (
        UniqueConstraint("run_id", "symbol", "timeframe", "decision_time", name="uq_forward_decisions_key"),
        Index("ix_forward_decisions_run_time", "run_id", "decision_time"),
        CheckConstraint("outcome IN ('LONG', 'SHORT', 'NO_TRADE')", name="outcome_valid"),
        CheckConstraint("mode IN ('live', 'catch_up')", name="mode_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("forward_runs.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    decision_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(48), nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signal_decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reasons: Mapped[list] = mapped_column(JSON, nullable=False)
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    evaluation_delay_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)
    snapshot_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PaperPosition(Base):
    """One SIMULATED position opened by a forward decision (Stage 14). ``plan`` (side, levels, size, cost
    assumptions) is fixed when it is created; ``state`` is a summary re-derived from stored bars and the append-only
    ``paper_position_events``. No order is ever sent anywhere."""

    __tablename__ = "paper_positions"
    __table_args__ = (
        UniqueConstraint("decision_id", name="uq_paper_positions_decision_id"),
        Index("ix_paper_positions_run_status", "run_id", "status"),
        CheckConstraint("side IN ('LONG', 'SHORT')", name="side_valid"),
        CheckConstraint("status IN ('pending_entry', 'open', 'closed', 'cancelled', 'conflict')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("forward_runs.id"), nullable=False)
    decision_id: Mapped[int] = mapped_column(_ID, ForeignKey("forward_decisions.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    side: Mapped[str] = mapped_column(String(5), nullable=False)
    decision_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    plan: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PaperPositionEvent(Base):
    """One simulated fill or cash event of a paper position (entry, take profit, stop, time exit, funding, ...).
    Append-only; a later re-simulation that disagrees with stored events is a conflict, never a rewrite."""

    __tablename__ = "paper_position_events"
    __table_args__ = (
        UniqueConstraint("position_id", "seq", name="uq_paper_position_events_key"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    position_id: Mapped[int] = mapped_column(_ID, ForeignKey("paper_positions.id"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    event_time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    data: Mapped[dict] = mapped_column(JSON, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class PaperEquityPoint(Base):
    """The SIMULATED account of a forward run at one tick: realized cash, mark-to-market equity, open positions,
    open risk and exposure (exact decimal strings). Append-only, one point per run and time."""

    __tablename__ = "paper_equity"
    __table_args__ = (
        UniqueConstraint("run_id", "time", name="uq_paper_equity_key"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    run_id: Mapped[int] = mapped_column(_ID, ForeignKey("forward_runs.id"), nullable=False)
    time: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    values: Mapped[dict] = mapped_column(JSON, nullable=False)


class PaperTick(Base):
    """One execution of the forward-test tick (Stage 14): collection, then every active run. ``running`` doubles as
    the lock against overlapping ticks (a stale one is marked ``abandoned``)."""

    __tablename__ = "paper_ticks"
    __table_args__ = (
        Index("ix_paper_ticks_started", "started_at", "id"),
        CheckConstraint("status IN ('running', 'completed', 'partial', 'failed', 'interrupted', 'abandoned')",
                        name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    collection_run_id: Mapped[int | None] = mapped_column(_ID, ForeignKey("collection_runs.id"), nullable=True)
    summary: Mapped[dict] = mapped_column(JSON, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class InstrumentCheck(Base):
    """One live readiness check of a USDT perpetual (Stage 14.1): the published contract specification, spread and
    order-book depth snapshots, and the measured cost estimates against the configured cost assumptions. Public market
    data only; append-only (a later check never changes an earlier one)."""

    __tablename__ = "instrument_checks"
    __table_args__ = (
        Index("ix_instrument_checks_symbol", "exchange", "symbol", "checked_at"),
        CheckConstraint("status IN ('ok', 'warning', 'failed', 'not_listed')", name="status_valid"),
    )

    id: Mapped[int] = mapped_column(_ID, primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    check_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
