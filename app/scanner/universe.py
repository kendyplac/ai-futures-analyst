"""Instrument universe discovery from the exchange's live instrument list (never hardcoded)."""

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.exchange import ExchangeAdapter
from app.market_data.universe import contract_rejection_reason

logger = logging.getLogger(__name__)

# Instrument id formats of USDT-margined perpetuals per exchange.
SYMBOL_PATTERNS = {
    "okx": re.compile(r"^(?P<base>[A-Z0-9]{1,30})-USDT-SWAP$"),
    "binance_usdm": re.compile(r"^(?P<base>[A-Z0-9]{1,30})USDT$"),
}


@dataclass(frozen=True, slots=True)
class Instrument:
    exchange: str
    symbol: str
    base_asset: str
    quote_asset: str
    listed_at: datetime | None
    quote_volume_24h: float | None  # approximate USDT turnover = base volume x last price; None if unknown
    last_price: float | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class UniverseSnapshot:
    exchange: str
    fetched_at: datetime
    total_listed: int
    eligible: list[Instrument] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)  # symbol -> reason
    liquidity_source: str | None = None
    liquidity_error: str | None = None
    http_requests: int = 0

    def summary(self) -> dict[str, Any]:
        reasons: dict[str, int] = {}
        for r in self.excluded.values():
            key = r.split("(")[0]
            reasons[key] = reasons.get(key, 0) + 1
        return {"exchange": self.exchange, "fetched_at": self.fetched_at, "total_listed": self.total_listed,
                "eligible": len(self.eligible), "excluded": len(self.excluded), "excluded_by_reason": reasons,
                "liquidity_source": self.liquidity_source, "liquidity_error": self.liquidity_error}


def validate_contract(exchange: str, contract: Any) -> str | None:
    """None if the contract is an active, USDT-margined crypto perpetual with valid metadata."""
    pattern = SYMBOL_PATTERNS.get(exchange)
    if pattern is None:
        return f"unsupported_exchange({exchange})"
    reason = contract_rejection_reason(contract)  # perpetual, USDT quote, crypto, trading
    if reason:
        return reason
    m = pattern.match(contract.symbol or "")
    if not m:
        return "invalid_symbol_format"
    if not contract.base_asset or not re.fullmatch(r"[A-Z0-9]{1,30}", contract.base_asset):
        return "invalid_base_asset"
    if m.group("base") != contract.base_asset:
        return "metadata_mismatch(symbol vs base asset)"
    return None


class RefreshCooldownError(Exception):
    """An exchange fetch was requested too soon after the previous attempt (successful or not)."""

    def __init__(self, retry_after: float, last_error: str | None = None) -> None:
        what = f"the last attempt failed ({last_error})" if last_error else "it was fetched recently"
        super().__init__(f"instrument list not requested again: {what}; retry after {retry_after:.0f}s")
        self.retry_after = retry_after
        self.last_error = last_error


class UniverseService:
    """Caches the eligible universe for ``ttl_seconds``; thread-safe; one refresh at a time.

    The cooldown (``refresh_cooldown_seconds``) is measured from the previous exchange ATTEMPT,
    whether it succeeded or failed, so an unauthenticated caller cannot turn the endpoint into a
    stream of exchange requests - not even while the exchange is failing. Calls are serialised by
    the lock, so parallel callers cannot slip past the cooldown. A failed attempt never discards
    the previous valid snapshot.

    * ``refresh=True`` inside the cooldown -> RefreshCooldownError.
    * ``throttle=True`` (API callers): a fetch needed because the cache is missing or expired is
      also subject to the cooldown; an expired snapshot is then returned (its ``fetched_at`` shows
      its age), and with no snapshot at all RefreshCooldownError is raised.
    * Default (scans): a missing/expired cache is fetched; scans have their own cooldown/interval.
    """

    def __init__(self, adapter: ExchangeAdapter, ttl_seconds: float, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 monotonic: Callable[[], float] = time.monotonic,
                 refresh_cooldown_seconds: float = 0.0) -> None:
        self._adapter = adapter
        self._ttl = ttl_seconds
        self._clock = clock
        self._monotonic = monotonic
        self._refresh_cooldown = refresh_cooldown_seconds
        self._lock = threading.Lock()
        self._cached: UniverseSnapshot | None = None
        self._cached_at = 0.0
        self._last_attempt: float | None = None  # monotonic time of the last exchange attempt
        self._last_error: str | None = None  # failure category of that attempt, if it failed

    def refresh_retry_after(self) -> float:
        """Seconds until a forced refresh is allowed again (0 = allowed now)."""
        with self._lock:
            return self._retry_after_locked()

    def _retry_after_locked(self) -> float:
        if self._last_attempt is None or self._refresh_cooldown <= 0:
            return 0.0
        return max(0.0, self._refresh_cooldown - (self._monotonic() - self._last_attempt))

    def get(self, *, refresh: bool = False, throttle: bool = False) -> UniverseSnapshot:
        """Cached snapshot; fetches when forced (``refresh``) or when the cache is missing/expired."""
        with self._lock:
            fresh = self._cached is not None and self._monotonic() - self._cached_at < self._ttl
            if fresh and not refresh:
                return self._cached  # type: ignore[return-value]
            if refresh or throttle:
                wait = self._retry_after_locked()
                if wait > 0:
                    if not refresh and self._cached is not None:
                        return self._cached  # expired but valid; no exchange request during the cooldown
                    raise RefreshCooldownError(wait, self._last_error)
            self._last_attempt = self._monotonic()  # recorded BEFORE the request: failures count too
            try:
                snap = self._discover()
            except ExchangeError as exc:
                self._last_error = exc.category.value
                raise  # the previous snapshot (if any) is kept untouched
            self._last_error = None
            self._cached, self._cached_at = snap, self._monotonic()
            return snap

    def _discover(self) -> UniverseSnapshot:
        exchange = self._adapter.name
        contracts = self._adapter.list_contracts()  # ExchangeError propagates: no universe without data
        requests = 1
        snap = UniverseSnapshot(exchange=exchange, fetched_at=self._clock(), total_listed=len(contracts))
        valid = []
        for c in contracts:
            reason = validate_contract(exchange, c)
            if reason:
                snap.excluded[c.symbol or "<missing>"] = reason
            else:
                valid.append(c)
        tickers: dict[str, Any] = {}
        fetch = getattr(self._adapter, "fetch_tickers", None)
        if callable(fetch):
            try:
                tickers = fetch()  # one batched request for every swap
                requests += 1
                snap.liquidity_source = f"{exchange} 24h tickers (base volume x last price, approximate)"
            except ExchangeError as exc:
                snap.liquidity_error = exc.category.value
                logger.warning("Ticker request failed (%s); liquidity unknown for this universe", exc.category.value)
        else:
            snap.liquidity_error = FailureCategory.UNSUPPORTED.value
        for c in valid:
            t = tickers.get(c.symbol)
            qv = float(t.volume_24h_base * t.last_price) if t is not None else None
            snap.eligible.append(Instrument(exchange, c.symbol, c.base_asset, c.quote_asset, c.onboard_date, qv,
                                            float(t.last_price) if t is not None else None))
        snap.http_requests = requests
        return snap
