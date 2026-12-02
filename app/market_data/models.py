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
class FundingRateSnapshot:
    """One instrument's entry of the exchange's current funding view (Stage 7.1).

    ``rate`` is the exchange's PREDICTED rate for the settlement at ``funding_time`` (it changes
    until then); ``settled_rate`` belongs to a settlement already made or in progress
    (``settle_state``). Fractions per funding interval, never percent. Missing fields stay None.
    """

    exchange: str
    symbol: str
    inst_type: str
    rate: Decimal
    funding_time: datetime
    next_funding_time: datetime | None
    prev_funding_time: datetime | None
    settled_rate: Decimal | None
    settle_state: str | None
    method: str | None
    formula_type: str | None
    ts: datetime  # exchange data return time
    source: str


@dataclass(frozen=True, slots=True)
class FundingRateSnapshotBatch:
    """All entries of one funding request; rows that failed validation are listed, not dropped silently."""

    items: list[FundingRateSnapshot]
    rejected: dict[str, str]  # instId (or "<row n>") -> reason


@dataclass(frozen=True, slots=True)
class FundingRateSettlement:
    """One settled funding period from the exchange's history (Stage 7.1)."""

    exchange: str
    symbol: str
    funding_time: datetime  # settlement time
    rate: Decimal  # the exchange's funding rate for this settlement (fraction)
    realized_rate: Decimal | None  # the rate actually applied (fraction); None if not published
    method: str | None
    formula_type: str | None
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
class OpenInterestSnapshot:
    """One instrument's current open interest as published (Stage 7.2). Three DIFFERENT units, each
    None when the exchange did not provide it - never zero, never derived from another."""

    exchange: str
    symbol: str
    inst_type: str
    contracts: Decimal | None  # OKX oi
    coin: Decimal | None  # OKX oiCcy (the contract's coin)
    usd: Decimal | None  # OKX oiUsd (exchange-computed USD value)
    ts: datetime  # exchange data return time
    source: str


@dataclass(frozen=True, slots=True)
class OpenInterestSnapshotBatch:
    items: list[OpenInterestSnapshot]
    rejected: dict[str, str]  # instId (or "<row n>") -> reason


@dataclass(frozen=True, slots=True)
class OpenInterestBucket:
    """One bar of the exchange's open-interest statistics (Stage 7.2). ``period_start`` is the bar label;
    the value belongs to the whole bar [period_start, period_start + period_seconds)."""

    exchange: str
    symbol: str
    period: str  # exchange bar name, e.g. "1H", "1D" (UTC+8 aligned), "1Dutc"
    period_seconds: int
    period_start: datetime
    contracts: Decimal | None
    coin: Decimal | None
    usd: Decimal | None
    source: str


@dataclass(frozen=True, slots=True)
class LongShortBucket:
    """One bar of an exchange long/short ratio series (Stage 7.3). ``dataset`` names the OKX statistic
    (accounts / top_accounts / top_positions / currency_accounts); ``symbol`` is an instrument id, or a
    currency for ``currency_accounts``. ``ratio`` is the exchange's long/short ratio exactly as published
    (dimensionless, not percent); None when the exchange sent no value."""

    exchange: str
    symbol: str
    dataset: str
    period: str
    period_seconds: int
    period_start: datetime
    ratio: Decimal | None
    source: str


@dataclass(frozen=True, slots=True)
class MarkPrice:
    exchange: str
    symbol: str
    mark_price: Decimal
    index_price: Decimal | None  # None when the exchange does not provide it
    ts: datetime
    source: str


@dataclass(frozen=True, slots=True)
class OrderBook:
    """A public order-book snapshot (Stage 14.1): price levels best first, sizes in CONTRACTS as published.
    Used only to MEASURE spread and depth for cost estimates; nothing is ever ordered."""

    exchange: str
    symbol: str
    bids: tuple[tuple[Decimal, Decimal], ...]  # (price, contracts), highest price first
    asks: tuple[tuple[Decimal, Decimal], ...]  # (price, contracts), lowest price first
    ts: datetime
    source: str


@dataclass(frozen=True, slots=True)
class LiquidationEvent:
    """One liquidation as published by the exchange's public liquidation stream (Stage 7.4).

    ``side`` is the side of the liquidation ORDER (OKX ``side``: "sell" closes a long position, "buy"
    closes a short one); ``liquidated_side`` is the position that was liquidated, derived from it.
    ``size`` is OKX ``sz`` exactly (contracts for SWAP/FUTURES), ``bankruptcy_price`` OKX ``bkPx`` (not a
    fill price), ``bankruptcy_loss`` OKX ``bkLoss`` as published (its currency is not documented)."""

    exchange: str
    inst_type: str
    symbol: str
    side: str
    pos_side: str | None
    liquidated_side: str
    size: Decimal
    bankruptcy_price: Decimal
    bankruptcy_loss: Decimal | None
    ccy: str | None
    ts: datetime
    source: str
