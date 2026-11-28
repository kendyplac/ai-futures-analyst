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
    # "crypto" unless the exchange says otherwise (tokenized stocks, commodities, ...).
    asset_class: str = "crypto"
    # Contract specification (Stage 7). None = the exchange did not provide it; never assumed.
    # Size of ONE contract = contract_value x contract_multiplier, in contract_value_ccy
    # (the base coin for linear contracts, e.g. 0.01 BTC; USD for inverse ones, e.g. 100 USD).
    contract_value: Decimal | None = None  # OKX ctVal
    contract_value_ccy: str | None = None  # OKX ctValCcy
    contract_multiplier: Decimal | None = None  # OKX ctMult
    settle_ccy: str | None = None  # OKX settleCcy (margin / settlement currency)
    contract_kind: str | None = None  # "linear" | "inverse" (OKX ctType)


@dataclass(frozen=True, slots=True)
class ConnectivityReport:
    ok: bool
    exchange: str
    failure_category: FailureCategory | None = None
    server_time: datetime | None = None
    clock_skew_ms: int | None = None
    latency_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Ticker:
    """Latest price and rolling 24h volume (base-asset units for linear contracts)."""

    exchange: str
    symbol: str
    last_price: Decimal
    volume_24h_base: Decimal
    ts: datetime
    source: str


@dataclass(frozen=True, slots=True)
class FundingRate:
    exchange: str
    symbol: str
    rate: Decimal  # current-period funding rate (fraction, not percent)
    funding_time: datetime  # when the current rate settles
    next_funding_time: datetime | None
    ts: datetime
    source: str


@dataclass(frozen=True, slots=True)
class OpenInterest:
    exchange: str
    symbol: str
    contracts: Decimal
    base_amount: Decimal | None
    usd_value: Decimal | None
    ts: datetime
    source: str


@dataclass(frozen=True, slots=True)
class MarkPrice:
    exchange: str
    symbol: str
    mark_price: Decimal
    index_price: Decimal | None  # None when the exchange does not provide it
    ts: datetime
    source: str
