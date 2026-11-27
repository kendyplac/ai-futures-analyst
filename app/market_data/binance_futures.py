"""Binance USDⓈ-M Futures public market-data adapter (no API keys).

Endpoints used (all public, GET, base URL ``https://fapi.binance.com``):

* ``/fapi/v1/ping``          connectivity
* ``/fapi/v1/time``          server time
* ``/fapi/v1/exchangeInfo``  contract metadata
* ``/fapi/v1/klines``        candles; max 1500 rows per request

NOTE: these details were written from knowledge of the public API. The official
documentation could not be fetched from the build environment, and Binance
returns HTTP 451 for the build environment's region, so nothing here has been
verified against live responses. See ARCHITECTURE.md / README.md.
"""

import logging
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.config import Settings
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.exchange import ExchangeAdapter
from app.market_data.models import Candle, ConnectivityReport, ContractInfo
from app.market_data.rate_limit import WeightRateLimiter
from app.market_data.timeframes import Timeframe, from_millis, to_millis
from app.market_data.validation import CandleValidationError, validate_candle

logger = logging.getLogger(__name__)

# Our Timeframe -> Binance "interval" parameter.
INTERVAL_MAP: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.H1: "1h",
    Timeframe.H4: "4h",
    Timeframe.D1: "1d",
}

MAX_KLINES_LIMIT = 1500
RETRYABLE = frozenset(
    {
        FailureCategory.TIMEOUT,
        FailureCategory.NETWORK,
        FailureCategory.RATE_LIMITED,
        FailureCategory.SERVER_ERROR,
    }
)


def klines_weight(limit: int) -> int:
    """Request weight of /fapi/v1/klines for a given limit."""
    if limit < 100:
        return 1
    if limit < 500:
        return 2
    if limit <= 1000:
        return 5
    return 10


class BinanceUsdmAdapter(ExchangeAdapter):
    name = "binance_usdm"
    source = "binance_usdm_rest"

    def __init__(
        self,
        *,
        base_url: str = "https://fapi.binance.com",
        client: httpx.Client | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 30.0,
        jitter: float = 0.1,
        weight_per_minute: int = 1200,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        rate_limiter: WeightRateLimiter | None = None,
    ) -> None:
        self._client = client or httpx.Client(
            base_url=base_url, timeout=timeout_seconds, headers={"User-Agent": "afa-market-data"}
        )
        self._owns_client = client is None
        self._max_retries = max_retries
        self._backoff_base = backoff_base_seconds
        self._backoff_max = backoff_max_seconds
        self._jitter = jitter
        self._sleep = sleep
        self._clock = clock
        self._limiter = rate_limiter or WeightRateLimiter(weight_per_minute, sleep=sleep)

    @classmethod
    def from_settings(cls, settings: Settings) -> "BinanceUsdmAdapter":
        return cls(
            base_url=settings.market_base_url,
            timeout_seconds=settings.request_timeout_seconds,
            max_retries=settings.retry_max_attempts,
            backoff_base_seconds=settings.retry_backoff_base_seconds,
            backoff_max_seconds=settings.retry_backoff_max_seconds,
            weight_per_minute=settings.rate_limit_weight_per_minute,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # ------------------------------------------------------------------ HTTP

    def _backoff_delay(self, attempt: int, retry_after: float | None) -> float:
        delay = min(self._backoff_max, self._backoff_base * (2**attempt))
        if retry_after is not None:
            delay = max(delay, min(retry_after, self._backoff_max))
        if self._jitter:
            delay += delay * self._jitter * random.random()
        return delay

    def _classify(self, response: httpx.Response) -> ExchangeError | None:
        code = response.status_code
        if code == 200:
            return None
        if code == 451:
            return ExchangeError(FailureCategory.REGIONAL_RESTRICTION, http_status=code)
        if code == 418:
            return ExchangeError(FailureCategory.IP_BANNED, http_status=code)
        if code == 429:
            return ExchangeError(FailureCategory.RATE_LIMITED, http_status=code)
        if code == 403:
            return ExchangeError(FailureCategory.ACCESS_DENIED, http_status=code)
        if code >= 500:
            return ExchangeError(FailureCategory.SERVER_ERROR, http_status=code)
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict) and "code" in body:
                detail = f"exchange_code={body['code']}"
        except ValueError:
            pass
        return ExchangeError(FailureCategory.HTTP_ERROR, detail, http_status=code)

    def _get_json(self, path: str, params: dict[str, Any] | None, weight: int) -> Any:
        last_error: ExchangeError | None = None
        for attempt in range(self._max_retries + 1):
            self._limiter.acquire(weight)
            retry_after: float | None = None
            try:
                response = self._client.get(path, params=params)
            except httpx.TimeoutException:
                last_error = ExchangeError(FailureCategory.TIMEOUT)
            except httpx.TransportError as exc:
                # Only the exception type: messages can contain URLs / proxy details.
                last_error = ExchangeError(FailureCategory.NETWORK, type(exc).__name__)
            else:
                error = self._classify(response)
                if error is None:
                    try:
                        return response.json()
                    except ValueError:
                        raise ExchangeError(
                            FailureCategory.MALFORMED_RESPONSE, "body is not JSON", http_status=200
                        ) from None
                last_error = error
                header = response.headers.get("Retry-After")
                if header is not None:
                    try:
                        retry_after = float(header)
                    except ValueError:
                        retry_after = None

            last_error.attempts = attempt + 1
            if last_error.category not in RETRYABLE or attempt >= self._max_retries:
                raise last_error
            delay = self._backoff_delay(attempt, retry_after)
            logger.warning(
                "Exchange request failed (%s), retry %d/%d in %.1fs",
                last_error.category.value,
                attempt + 1,
                self._max_retries,
                delay,
            )
            self._sleep(delay)
        raise last_error  # pragma: no cover - loop always raises or returns

    # ------------------------------------------------------------ public API

    def server_time(self) -> datetime:
        data = self._get_json("/fapi/v1/time", None, weight=1)
        try:
            return from_millis(int(data["serverTime"]))
        except (KeyError, TypeError, ValueError):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "bad serverTime") from None

    def check_connectivity(self) -> ConnectivityReport:
        started = time.monotonic()
        try:
            self._get_json("/fapi/v1/ping", None, weight=1)
            server_time = self.server_time()
        except ExchangeError as exc:
            return ConnectivityReport(ok=False, exchange=self.name, failure_category=exc.category)
        latency_ms = int((time.monotonic() - started) * 1000)
        skew = to_millis(server_time) - to_millis(self._clock())
        return ConnectivityReport(
            ok=True,
            exchange=self.name,
            server_time=server_time,
            clock_skew_ms=skew,
            latency_ms=latency_ms,
        )

    def list_contracts(self) -> list[ContractInfo]:
        data = self._get_json("/fapi/v1/exchangeInfo", None, weight=1)
        if not isinstance(data, dict) or not isinstance(data.get("symbols"), list):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "exchangeInfo has no symbols")
        contracts = []
        for raw in data["symbols"]:
            if not isinstance(raw, dict) or not isinstance(raw.get("symbol"), str):
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "symbol entry invalid")
            onboard = raw.get("onboardDate")
            contracts.append(
                ContractInfo(
                    symbol=raw["symbol"],
                    base_asset=str(raw.get("baseAsset", "")),
                    quote_asset=str(raw.get("quoteAsset", "")),
                    contract_type=str(raw.get("contractType", "")),
                    status=str(raw.get("status", "")),
                    onboard_date=from_millis(onboard) if isinstance(onboard, int) else None,
                    price_precision=raw.get("pricePrecision"),
                    quantity_precision=raw.get("quantityPrecision"),
                )
            )
        return contracts

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        interval = INTERVAL_MAP.get(timeframe)
        if interval is None:
            raise ExchangeError(FailureCategory.UNSUPPORTED, f"timeframe {timeframe}")
        if not 1 <= limit <= MAX_KLINES_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_KLINES_LIMIT}")
        params: dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time is not None:
            params["startTime"] = to_millis(start_time)
        if end_time is not None:
            params["endTime"] = to_millis(end_time)
        data = self._get_json("/fapi/v1/klines", params, weight=klines_weight(limit))
        if not isinstance(data, list):
            raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "klines is not a list")
        now_ms = to_millis(self._clock())
        candles = [self._parse_kline(symbol, timeframe, row, now_ms) for row in data]
        candles.sort(key=lambda c: c.open_time)
        return candles

    # --------------------------------------------------------------- parsing

    def _parse_kline(self, symbol: str, timeframe: Timeframe, row: Any, now_ms: int) -> Candle:
        # Row layout: [openTime, open, high, low, close, volume, closeTime,
        #              quoteVolume, trades, takerBuyBase, takerBuyQuote, ignore]
        try:
            if not isinstance(row, list) or len(row) < 9:
                raise ValueError("row too short")
            open_ms, close_ms = int(row[0]), int(row[6])
            if isinstance(row[0], bool) or isinstance(row[6], bool):
                raise ValueError("bool timestamp")
            candle = Candle(
                exchange=self.name,
                symbol=symbol,
                timeframe=timeframe,
                open_time=from_millis(open_ms),
                close_time=from_millis(close_ms),
                open=Decimal(str(row[1])),
                high=Decimal(str(row[2])),
                low=Decimal(str(row[3])),
                close=Decimal(str(row[4])),
                volume=Decimal(str(row[5])),
                quote_volume=Decimal(str(row[7])),
                trade_count=int(row[8]),
                is_final=close_ms < now_ms,
                source=self.source,
            )
            validate_candle(candle)
        except (ValueError, TypeError, InvalidOperation, CandleValidationError, OverflowError) as exc:
            raise ExchangeError(
                FailureCategory.MALFORMED_RESPONSE, f"invalid kline: {exc}"
            ) from None
        return candle
