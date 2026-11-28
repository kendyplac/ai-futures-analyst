"""Dataset registry: which table stores which record, its natural key, allowed filters and units.

The repository only accepts filters listed here (no arbitrary column names from callers), and the
``units`` map documents - and lets tests check - what every numeric column contains.
"""

from dataclasses import dataclass

from app.database.models import (
    DerivativeFundingRate,
    DerivativeLiquidation,
    DerivativeLongShortRatio,
    DerivativeOpenInterest,
)
from app.derivatives.models import FundingRateRecord, LiquidationRecord, LongShortRatioRecord, OpenInterestRecord


@dataclass(frozen=True, slots=True)
class Dataset:
    name: str
    model: type
    record: type
    key: tuple[str, ...]  # natural key = the table's unique constraint
    filters: frozenset[str]  # equality filters callers may use
    units: dict[str, str]  # numeric column -> unit (and where its currency lives)
    # Filters every read MUST give, because rows that differ in them are different measurements
    # (e.g. a funding estimate vs a settled rate). Without them a "latest" value would be arbitrary.
    required_filters: tuple[str, ...] = ()
    # Columns besides received_at / source that do not make a re-delivery of the same fact a conflict.
    # Liquidations (Stage 7.4): available_at = when the stream delivered the event, so a re-push of the
    # same event is a duplicate (the first delivery stays stored), not a conflicting value.
    ignored_for_conflict: frozenset[str] = frozenset()


DATASETS: dict[str, Dataset] = {
    "funding": Dataset(
        "funding", DerivativeFundingRate, FundingRateRecord,
        key=("exchange", "symbol", "kind", "funding_time", "slot_time"),
        filters=frozenset({"kind", "source", "period_seconds"}),
        required_filters=("kind",),
        units={"rate": "fraction per funding interval (not percent)",
               "realized_rate": "fraction per funding interval (not percent)",
               "interval_seconds": "seconds"},
    ),
    "open_interest": Dataset(
        "open_interest", DerivativeOpenInterest, OpenInterestRecord,
        key=("exchange", "symbol", "source", "period_seconds", "slot_time"),
        filters=frozenset({"source", "period_seconds"}),
        required_filters=("source", "period_seconds"),
        units={"oi_contracts": "contracts", "oi_coin": "coin, currency in oi_coin_ccy",
               "oi_usd": "USD notional, currency in oi_usd_ccy"},
    ),
    "long_short": Dataset(
        "long_short", DerivativeLongShortRatio, LongShortRatioRecord,
        key=("exchange", "scope", "symbol", "metric", "source", "period_seconds", "slot_time"),
        filters=frozenset({"scope", "metric", "source", "period_seconds"}),
        # source is required too (Stage 7.3): it names the bar alignment, so e.g. OKX 1D (UTC+8) and
        # 1Dutc (both 86,400 s) of the same metric can never be read as one series.
        required_filters=("scope", "metric", "source", "period_seconds"),
        units={"ratio": "dimensionless ratio (not percent)"},
    ),
    "liquidations": Dataset(
        "liquidations", DerivativeLiquidation, LiquidationRecord,
        key=("exchange", "symbol", "slot_time", "liquidated_side", "size_contracts", "bankruptcy_price"),
        filters=frozenset({"liquidated_side", "source"}),
        ignored_for_conflict=frozenset({"available_at"}),
        units={"size_contracts": "contracts", "contract_value": "size of one contract, currency in contract_value_ccy",
               "size_coin": "coin, currency in size_coin_ccy",
               "bankruptcy_price": "price, quote currency in price_ccy (bankruptcy price, not a fill)",
               "bankruptcy_loss": "as published by the exchange"},
    ),
}


def dataset_for(record: object) -> Dataset:
    name = getattr(type(record), "DATASET", None)
    if name not in DATASETS:
        raise TypeError(f"{type(record).__name__} is not a derivatives record")
    return DATASETS[name]
