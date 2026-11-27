"""Exchange-independent domain types for market data."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.market_data.errors import FailureCategory
from app.market_data.timeframes import Timeframe


@dataclass(frozen=True, slots=True)
class Candle:
    """One OHLCV candle. All times are timezone-aware UTC.

    ``is_final`` is False for a candle whose period has not ended yet
    (provisional); such a candle may still change.
    """

    exchange: str
    symbol: str
    timeframe: Timeframe
    open_time: datetime
    close_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None
    trade_count: int | None
    is_final: bool
    source: str


@dataclass(frozen=True, slots=True)
class ContractInfo:
    symbol: str
    base_asset: str
    quote_asset: str
    contract_type: str
    status: str
    onboard_date: datetime | None = None
    price_precision: int | None = None
    quantity_precision: int | None = None


@dataclass(frozen=True, slots=True)
class ConnectivityReport:
    ok: bool
    exchange: str
    failure_category: FailureCategory | None = None
    server_time: datetime | None = None
    clock_skew_ms: int | None = None
    latency_ms: int | None = None
