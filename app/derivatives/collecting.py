"""Shared building blocks of the derivatives collectors (funding, open interest, ...).

Extracted unchanged from the Stage 7.1 funding collector so later collectors do not duplicate it:
* RunLimits - per-run request budget and circuit breaker (fatal error or N consecutive failures);
* run_with_timeout - a CancelToken cancelled after the job timeout, honoured by the shared HTTP layer;
* eligible_usdt_perpetual / select_instruments - the instrument universe (active USDT crypto
  perpetuals) and the most-liquid-first selection.
Nothing here calls an exchange by itself or runs on import.
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.market_data.cancellation import CancelToken, cancellation_scope
from app.market_data.errors import FATAL_FOR_RUN, ExchangeError
from app.market_data.models import ContractInfo
from app.market_data.universe import contract_rejection_reason

logger = logging.getLogger(__name__)


class CollectorDisabled(RuntimeError):
    """AFA_DERIVATIVES_ENABLED is false."""


class BudgetExhausted(RuntimeError):
    """The run's request budget is used up."""


@dataclass
class RunLimits:
    """Per-run limits: request budget and circuit breaker."""

    budget: int
    max_failures: int
    requests: int = 0
    consecutive_failures: int = 0
    stopped: str | None = None

    def spend(self) -> None:
        if self.requests >= self.budget:
            self.stopped = self.stopped or f"request_budget_exhausted({self.budget})"
            raise BudgetExhausted(self.stopped)
        self.requests += 1

    def ok(self) -> None:
        self.consecutive_failures = 0

    def failed(self, exc: ExchangeError) -> None:
        self.consecutive_failures += 1
        if exc.category in FATAL_FOR_RUN:
            self.stopped = f"fatal_exchange_error({exc.category.value})"
        elif self.consecutive_failures >= self.max_failures:
            self.stopped = f"circuit_open({self.consecutive_failures} consecutive failures, last: {exc.category.value})"


def check_enabled(settings: Any) -> None:
    if not settings.derivatives_enabled:
        raise CollectorDisabled("derivatives collection is disabled (AFA_DERIVATIVES_ENABLED=false)")


def run_with_timeout(timeout_seconds: float, fn: Callable[[CancelToken], Any]) -> Any:
    """Run ``fn`` with a job timeout: the token is cancelled after ``timeout_seconds`` and every HTTP
    attempt / retry sleep of the shared adapter honours it."""
    token = CancelToken()
    timer = threading.Timer(timeout_seconds, token.cancel, args=("job_timeout",))
    timer.daemon = True
    timer.start()
    try:
        with cancellation_scope(token):
            return fn(token)
    finally:
        timer.cancel()


def eligible_usdt_perpetual(contract: ContractInfo) -> bool:
    """Active USDT-margined crypto perpetual (inverse, equity/commodity swaps, X-Perps excluded)."""
    return contract_rejection_reason(contract) is None and contract.symbol.endswith("-USDT-SWAP")


@dataclass
class Selection:
    selected: list[str]
    not_eligible: list[str]
    liquidity_order: bool  # False: tickers unavailable, instruments taken alphabetically


def select_instruments(adapter: Any, contracts: dict[str, ContractInfo], symbols: list[str] | None,
                       max_symbols: int, run: RunLimits) -> Selection:
    """Explicit symbols (validated against the eligible contracts), else the most liquid by 24h
    turnover (one tickers request; alphabetical if it fails), at most ``max_symbols``."""
    if symbols:
        wanted = list(dict.fromkeys(s.strip().upper() for s in symbols))
        return Selection([s for s in wanted if s in contracts][:max_symbols],
                         [s for s in wanted if s not in contracts], True)
    try:
        run.spend()
        tickers = adapter.fetch_tickers()
    except ExchangeError as exc:
        logger.warning("Tickers unavailable (%s): instruments taken alphabetically", exc.category.value)
        return Selection(sorted(contracts)[:max_symbols], [], False)

    def turnover(sym: str) -> float:
        t = tickers.get(sym)
        return float(t.volume_24h_base * t.last_price) if t is not None else -1.0

    return Selection(sorted(contracts, key=lambda s: (-turnover(s), s))[:max_symbols], [], True)


def utc_arg(value: datetime, what: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what} must be a timezone-aware datetime")
    return value.astimezone(UTC)
