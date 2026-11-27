"""Exchange adapter interface.

Every exchange implements :class:`ExchangeAdapter`. The rest of the system only
depends on this interface, so adding an exchange means adding one adapter and
registering it in :func:`create_adapter`. There is deliberately NO fallback
between exchanges: if the configured exchange fails, the failure is reported.
"""

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Literal

from app.config import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import (
    Candle,
    ConnectivityReport,
    ContractInfo,
    FundingRate,
    MarkPrice,
    OpenInterest,
    Ticker,
)
from app.market_data.timeframes import Timeframe


class ExchangeAdapter(ABC):
    name: str  # stable identifier stored in the database, e.g. "binance_usdm"
    source: str  # data-source label stored with each candle
    # How fetch_candles trims a range holding more than ``limit`` candles:
    # "forward" returns the OLDEST ``limit`` (page by moving the start forward);
    # "backward" returns the NEWEST ``limit`` (page by moving the end backward).
    pagination: Literal["forward", "backward"] = "forward"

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

    # Optional derivatives / ticker data. Adapters that do not implement a call
    # say so explicitly instead of returning anything made up.
    def _unsupported(self, what: str) -> ExchangeError:
        return ExchangeError(FailureCategory.UNSUPPORTED, f"{what} not implemented for {self.name}")

    def fetch_ticker(self, symbol: str) -> Ticker:
        raise self._unsupported("ticker")

    def fetch_funding_rate(self, symbol: str) -> FundingRate:
        raise self._unsupported("funding rate")

    def fetch_open_interest(self, symbol: str) -> OpenInterest:
        raise self._unsupported("open interest")

    def fetch_mark_price(self, symbol: str) -> MarkPrice:
        raise self._unsupported("mark price")

    @abstractmethod
    def close(self) -> None: ...


EXCHANGE_NAMES = ("binance_usdm", "okx")


def create_adapter(settings: Settings, name: str | None = None) -> ExchangeAdapter:
    """Build the adapter for ``name`` (default: ``settings.market_exchange``)."""
    name = name or settings.market_exchange
    if name == "binance_usdm":
        from app.market_data.binance_futures import BinanceUsdmAdapter

        return BinanceUsdmAdapter.from_settings(settings)
    if name == "okx":
        from app.market_data.okx import OkxSwapAdapter

        return OkxSwapAdapter.from_settings(settings)
    raise ExchangeError(FailureCategory.UNSUPPORTED, f"unknown exchange {name!r}")
