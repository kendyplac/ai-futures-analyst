"""HTTP fetching of feeds (Stage 8): conditional GET, size cap, per-host rate limit, bounded retries.

Reuses the market-data HTTP building blocks (``WeightRateLimiter``, ``FailureCategory`` / ``ExchangeError``,
the retryable set, cooperative cancellation) - the JSON exchange adapter itself cannot read XML.

* Conditional GET: the stored ``ETag`` / ``Last-Modified`` are sent as ``If-None-Match`` /
  ``If-Modified-Since``; 304 means "unchanged" (no body, nothing to parse).
* The body is read in chunks and refused (MALFORMED_RESPONSE) as soon as it exceeds ``max_bytes``;
  nothing is truncated silently. A non-XML content type (e.g. an HTML error page) is refused too.
* Redirects are NOT followed: a feed that moves is reported (HTTP_ERROR with its status) instead of being
  followed to a host nobody approved.
* Failures map to the existing categories: 403 ACCESS_DENIED, 418 IP_BANNED, 429 RATE_LIMITED, 451
  REGIONAL_RESTRICTION, 5xx SERVER_ERROR, timeouts and transport errors. Only TIMEOUT, NETWORK, SERVER_ERROR
  and RATE_LIMITED are retried, with exponential backoff; a 429 is retried only when its ``Retry-After`` fits
  within ``backoff_max`` - a longer wait is reported (``retry_after``) and the collector backs the source off.
  403 / 451 / 418 are never retried and never worked around.
"""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from app.market_data.cancellation import cancellable_sleep, raise_if_cancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.http_base import RETRYABLE
from app.market_data.rate_limit import WeightRateLimiter

logger = logging.getLogger(__name__)

XML_CONTENT_TYPES = ("xml", "rss", "atom")


@dataclass(frozen=True, slots=True)
class FetchResult:
    status: int  # 200 or 304
    body: bytes | None
    etag: str | None
    last_modified: str | None
    attempts: int

    @property
    def not_modified(self) -> bool:
        return self.status == 304


class FetchError(ExchangeError):
    """An ExchangeError with the server's Retry-After (seconds), when it sent one."""

    def __init__(self, category: FailureCategory, detail: str = "", *, http_status: int | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__(category, detail, http_status=http_status)
        self.retry_after = retry_after


def _retry_after(response: httpx.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if header is None:
        return None
    try:
        value = float(header)
    except ValueError:
        return None  # an HTTP-date is not interpreted: the collector's own back-off applies
    return value if value >= 0 else None


def _classify(response: httpx.Response) -> FetchError | None:
    code = response.status_code
    if code in (200, 304):
        return None
    retry_after = _retry_after(response)
    category = {451: FailureCategory.REGIONAL_RESTRICTION, 418: FailureCategory.IP_BANNED,
                429: FailureCategory.RATE_LIMITED, 403: FailureCategory.ACCESS_DENIED}.get(code)
    if category is None:
        category = FailureCategory.SERVER_ERROR if code >= 500 else FailureCategory.HTTP_ERROR
    detail = "redirect not followed" if 300 <= code < 400 else ""
    return FetchError(category, detail, http_status=code, retry_after=retry_after)


class FeedFetcher:
    def __init__(self, *, user_agent: str, timeout_seconds: float, max_bytes: int, requests_per_minute_per_host: int,
                 max_retries: int = 2, backoff_base_seconds: float = 1.0, backoff_max_seconds: float = 30.0,
                 jitter: float = 0.1, client: httpx.Client | None = None, sleep: Callable[[float], None] = time.sleep,
                 limiter_clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client or httpx.Client(timeout=timeout_seconds, follow_redirects=False,
                                              headers={"User-Agent": user_agent})
        self._owns_client = client is None
        self._user_agent = user_agent
        self._max_bytes = max_bytes
        self._per_minute = requests_per_minute_per_host
        self._max_retries = max_retries
        self._backoff_base, self._backoff_max, self._jitter = backoff_base_seconds, backoff_max_seconds, jitter
        self._sleep = sleep
        self._limiter_clock = limiter_clock
        self._limiters: dict[str, WeightRateLimiter] = {}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _limiter(self, host: str) -> WeightRateLimiter:
        if host not in self._limiters:
            self._limiters[host] = WeightRateLimiter(self._per_minute, clock=self._limiter_clock, sleep=self._sleep)
        return self._limiters[host]

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        delay = min(self._backoff_max, self._backoff_base * (2 ** attempt))
        if retry_after is not None:
            delay = max(delay, retry_after)
        return delay + (delay * self._jitter * random.random() if self._jitter else 0.0)

    def _read(self, url: str, headers: dict[str, str]) -> tuple[httpx.Response, bytes]:
        with self._client.stream("GET", url, headers={"User-Agent": self._user_agent, **headers}) as response:
            chunks, size = [], 0
            if response.status_code == 200:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > self._max_bytes:
                        raise FetchError(FailureCategory.MALFORMED_RESPONSE,
                                         f"response larger than {self._max_bytes} bytes", http_status=200)
                    chunks.append(chunk)
            return response, b"".join(chunks)

    def get(self, url: str, *, etag: str | None = None, last_modified: str | None = None,
            content_types: tuple[str, ...] = XML_CONTENT_TYPES) -> FetchResult:
        """One GET with the rules above; ``content_types``: accepted content-type fragments (default: XML feeds;
        the Stage 9 macro collector passes its sources' own, e.g. ("json",))."""
        host = urlsplit(url).hostname or ""
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        last_error: FetchError | None = None
        for attempt in range(self._max_retries + 1):
            raise_if_cancelled()
            self._limiter(host).acquire(1)
            raise_if_cancelled()
            try:
                response, body = self._read(url, headers)
            except httpx.TimeoutException:
                last_error = FetchError(FailureCategory.TIMEOUT)
            except httpx.TransportError as exc:
                last_error = FetchError(FailureCategory.NETWORK, type(exc).__name__)  # never the URL / proxy text
            else:
                last_error = _classify(response)
                if last_error is None:
                    if response.status_code == 200:
                        ctype = response.headers.get("content-type", "").lower()
                        if not any(t in ctype for t in content_types):
                            raise FetchError(FailureCategory.MALFORMED_RESPONSE,
                                             f"unexpected content type {ctype[:40]!r}", http_status=200)
                    raise_if_cancelled()
                    return FetchResult(response.status_code, body if response.status_code == 200 else None,
                                       response.headers.get("ETag"), response.headers.get("Last-Modified"), attempt + 1)
            last_error.attempts = attempt + 1
            retryable = last_error.category in RETRYABLE and (
                last_error.category is not FailureCategory.RATE_LIMITED
                or last_error.retry_after is None or last_error.retry_after <= self._backoff_max)
            if not retryable or attempt >= self._max_retries:
                raise last_error
            delay = self._delay(attempt, last_error.retry_after)
            logger.warning("Feed request failed (%s), retry %d/%d in %.1fs", last_error.category.value, attempt + 1,
                           self._max_retries, delay)
            cancellable_sleep(delay, self._sleep)
        raise last_error  # pragma: no cover - the loop always returns or raises
