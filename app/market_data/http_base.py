"""Shared HTTP behaviour for REST exchange adapters.

Retries with exponential backoff, client-side rate limiting and mapping of HTTP
failures to :class:`FailureCategory` live here once; exchange adapters only add
their own endpoints, payload parsing and (optionally) body-level error mapping.
"""

import logging
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from app.market_data.cancellation import cancellable_sleep, raise_if_cancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.exchange import ExchangeAdapter
from app.market_data.rate_limit import WeightRateLimiter

logger = logging.getLogger(__name__)

RETRYABLE = frozenset(
    {
        FailureCategory.TIMEOUT,
        FailureCategory.NETWORK,
        FailureCategory.RATE_LIMITED,
        FailureCategory.SERVER_ERROR,
    }
)


class HttpExchangeAdapter(ExchangeAdapter):
    def __init__(
        self,
        *,
        base_url: str,
        rate_limiter: WeightRateLimiter,
        client: httpx.Client | None = None,
        timeout_seconds: float = 10.0,
        max_retries: int = 4,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 30.0,
        jitter: float = 0.1,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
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
        self._limiter = rate_limiter

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # ------------------------------------------------------------- hooks

    def _check_payload(self, data: Any) -> ExchangeError | None:
        """Body-level error detection for exchanges that report errors with HTTP 200."""
        return None

    # -------------------------------------------------------------- HTTP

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

    def _get_json(self, path: str, params: dict[str, Any] | None, weight: int = 1) -> Any:
        last_error: ExchangeError | None = None
        for attempt in range(self._max_retries + 1):
            # Cooperative cancellation (no-op unless the calling thread installed a CancelToken):
            # nothing new is sent after cancellation; an in-flight request ends within its timeout.
            raise_if_cancelled()
            self._limiter.acquire(weight)
            raise_if_cancelled()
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
                        data = response.json()
                    except ValueError:
                        raise ExchangeError(
                            FailureCategory.MALFORMED_RESPONSE, "body is not JSON", http_status=200
                        ) from None
                    error = self._check_payload(data)
                    if error is None:
                        raise_if_cancelled()  # a cancelled caller must not store a late response
                        return data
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
            cancellable_sleep(delay, self._sleep)
        raise last_error  # pragma: no cover - loop always raises or returns
