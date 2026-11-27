"""Market data ingestion: exchange adapters, symbol universe, storage and sync."""

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.exchange import ExchangeAdapter, create_adapter
from app.market_data.models import Candle, ConnectivityReport, ContractInfo
from app.market_data.timeframes import Timeframe

__all__ = [
    "Candle",
    "ConnectivityReport",
    "ContractInfo",
    "ExchangeAdapter",
    "ExchangeError",
    "FailureCategory",
    "Timeframe",
    "create_adapter",
]
