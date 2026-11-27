"""Exchange adapter interface.

Every exchange implements :class:`ExchangeAdapter`. The rest of the system only
depends on this interface, so adding an exchange means adding one adapter and
registering it in :func:`create_adapter`. There is deliberately NO fallback
between exchanges: if the configured exchange fails, the failure is reported.
"""

from abc import ABC, abstractmethod
from datetime import datetime

from app.config import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import Candle, ConnectivityReport, ContractInfo
from app.market_data.timeframes import Timeframe


class ExchangeAdapter(ABC):
    name: str  # stable identifier stored in the database, e.g. "binance_usdm"
    source: str  # data-source label stored with each candle

    @abstractmethod
    def check_connectivity(self) -> ConnectivityReport:
        """Never raises; reports failures through the report."""

    @abstractmethod
    def server_time(self) -> datetime: ...

    @abstractmethod
    def list_contracts(self) -> list[ContractInfo]:
        """All contracts the exchange lists (any status/type)."""

    @abstractmethod
    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        """Candles ordered by open_time; ``start_time``/``end_time`` filter by open time (inclusive)."""

    def fetch_latest_candle(self, symbol: str, timeframe: Timeframe) -> Candle | None:
        """Most recent candle; usually the still-forming one (``is_final`` False)."""
        candles = self.fetch_candles(symbol, timeframe, limit=1)
        return candles[-1] if candles else None

    @abstractmethod
    def close(self) -> None: ...


def create_adapter(settings: Settings) -> ExchangeAdapter:
    if settings.market_exchange == "binance_usdm":
        from app.market_data.binance_futures import BinanceUsdmAdapter

        return BinanceUsdmAdapter.from_settings(settings)
    raise ExchangeError(
        FailureCategory.UNSUPPORTED, f"unknown exchange {settings.market_exchange!r}"
    )
