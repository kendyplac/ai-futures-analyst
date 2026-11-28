"""Funding-rate collector (Stage 7.1): OKX public REST -> validated records -> derivatives repository.

Two collection paths, both one-shot (nothing runs on import, nothing is scheduled):

* ``collect_current`` - the exchange's current funding view of every perpetual in ONE request
  (``/api/v5/public/funding-rate?instId=ANY``), plus the instrument list (and tickers to pick the
  most liquid instruments when no symbols are given). Stored as ``kind='estimate'``: the exchange's
  predicted rate for the next settlement, observed at the exchange's ``ts``. It changes until
  ``funding_time`` and is therefore never treated as a settled rate.
* ``backfill`` - settled rates from ``/api/v5/public/funding-rate-history`` (paged, newest first,
  max 400 rows per request, about three months kept by OKX), stored as ``kind='settled'``.
  This is the only source of settled rates.

Time model (no lookahead):
* estimate: event_time = available_at = exchange ``ts``; received_at = our clock;
* settled: event_time = funding_time; available_at = funding_time + the finality grace
  (AFA_DERIVATIVES_INTERVAL_FINALITY_GRACE_SECONDS): a settlement is only used once it is safely
  over; settlements younger than that are skipped and picked up by a later run.

Funding intervals are taken from the exchange's timestamps, never assumed to be 8 h:
* estimate: interval = funding_time - prev_funding_time (the period the predicted rate pays for);
* settled: interval = this funding_time - the previous settlement's funding_time, from the fetched
  history (one older settlement is always fetched for that); unknown -> None, never a guess.

Safety: public endpoints only, no keys. Requests go through the shared adapter (rate limiter,
retries with backoff, timeouts, CancelToken checks). Every run has a request budget, a circuit
breaker for consecutive failures, and a job timeout that cancels it cooperatively. All writes of
one instrument are atomic (repository.save). No orders, no signals.
"""

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.database.models import DerivativeFundingRate
from app.database.types import fit_decimal
from app.derivatives.models import FundingKind, FundingRateRecord, Timing, TimingError, finality_grace
from app.derivatives.repository import DerivativesRepository
from app.derivatives.units import UnitError, fraction
from app.market_data.cancellation import CancelToken, OperationCancelled, cancellation_scope
from app.market_data.errors import FATAL_FOR_RUN, ExchangeError, FailureCategory
from app.market_data.models import ContractInfo, FundingRateSettlement, FundingRateSnapshot
from app.market_data.universe import contract_rejection_reason

logger = logging.getLogger(__name__)

SOURCE_CURRENT = "okx_rest_funding_rate"
SOURCE_HISTORY = "okx_rest_funding_history"


class CollectorDisabled(RuntimeError):
    """AFA_DERIVATIVES_ENABLED is false."""


class BudgetExhausted(RuntimeError):
    """The run's request budget is used up."""


@dataclass
class _Run:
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


@dataclass
class CurrentReport:
    received_at: datetime
    requests: int = 0
    instruments_selected: int = 0
    stored: int = 0
    skipped_recent: int = 0  # a stored estimate is younger than AFA_DERIVATIVES_SNAPSHOT_MIN_INTERVAL_SECONDS
    missing: list[str] = field(default_factory=list)  # selected, but absent from the exchange response
    not_eligible: list[str] = field(default_factory=list)  # requested symbols that are not USDT crypto perpetuals
    rejected: dict[str, str] = field(default_factory=dict)  # rows that failed validation
    liquidity_order: bool = True  # False: tickers unavailable, instruments taken alphabetically
    save: Any = None
    stopped: str | None = None
    error: str | None = None


@dataclass
class BackfillReport:
    symbol: str
    start: datetime
    end: datetime
    requests: int = 0
    pages: int = 0
    fetched: int = 0
    in_range: int = 0
    skipped_too_recent: int = 0  # settlements younger than funding_time + finality grace
    interval_unknown: int = 0  # the previous settlement was not available
    invalid: dict[str, str] = field(default_factory=dict)  # funding_time -> why the settlement was not stored
    oldest_available: datetime | None = None
    reached_history_start: bool = False  # the exchange returned no older settlement
    save: Any = None
    stopped: str | None = None
    error: str | None = None


class FundingCollector:
    def __init__(self, settings: Settings, repository: DerivativesRepository, adapter: Any, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._s = settings
        self._repo = repository
        self._adapter = adapter
        self._clock = clock

    # ------------------------------------------------------------ run control

    def _check_enabled(self) -> None:
        if not self._s.derivatives_enabled:
            raise CollectorDisabled("derivatives collection is disabled (AFA_DERIVATIVES_ENABLED=false)")

    def _guarded(self, fn: Callable[[CancelToken], Any]) -> Any:
        """Run ``fn`` with a job timeout: the token is cancelled after AFA_DERIVATIVES_JOB_TIMEOUT_SECONDS
        and every HTTP attempt / retry sleep of the shared adapter honours it."""
        token = CancelToken()
        timer = threading.Timer(self._s.derivatives_job_timeout_seconds, token.cancel, args=("job_timeout",))
        timer.daemon = True
        timer.start()
        try:
            with cancellation_scope(token):
                return fn(token)
        finally:
            timer.cancel()

    # ------------------------------------------------------------ current funding

    def collect_current(self, symbols: Iterable[str] | None = None) -> CurrentReport:
        self._check_enabled()
        return self._guarded(lambda token: self._collect_current(list(symbols) if symbols else None))

    def _collect_current(self, symbols: list[str] | None) -> CurrentReport:
        run = _Run(self._s.derivatives_request_budget_per_cycle, self._s.derivatives_max_consecutive_failures)
        report = CurrentReport(received_at=self._clock())
        try:
            run.spend()
            contracts = {c.symbol: c for c in self._adapter.list_contracts() if _eligible(c)}
            selected = self._select(contracts, symbols, run, report)
            run.spend()
            batch = self._adapter.fetch_funding_rates_all()
            received = self._clock()
            report.received_at = received
        except (BudgetExhausted, OperationCancelled) as exc:
            report.stopped = run.stopped or getattr(exc, "reason", "cancelled")
            report.requests = run.requests
            return report
        except ExchangeError as exc:
            report.error = f"exchange error: {exc.category.value}"
            report.requests = run.requests
            return report
        report.requests = run.requests
        by_symbol = {item.symbol: item for item in batch.items}
        report.rejected = {k: v for k, v in batch.rejected.items() if k in selected or k.startswith("<row")}
        report.instruments_selected = len(selected)
        min_gap = timedelta(seconds=self._s.derivatives_snapshot_min_interval_seconds)
        records = []
        for symbol in selected:
            snap = by_symbol.get(symbol)
            if snap is None:
                if symbol not in report.rejected:
                    report.missing.append(symbol)  # not in the response: missing, never zero
                continue
            try:
                record = estimate_record(snap, received)
            except (TimingError, UnitError, ValueError) as exc:
                report.rejected[symbol] = f"invalid: {exc}"
                continue
            last = self._repo.latest("funding", exchange=snap.exchange, symbol=symbol, as_of=received,
                                     filters={"kind": FundingKind.ESTIMATE.value})
            if last is not None and record.timing.event_time - last.event_time < min_gap:
                report.skipped_recent += 1
                continue
            records.append(record)
        try:
            report.save = self._repo.save(records) if records else None
        except SQLAlchemyError as exc:  # atomic: nothing of this run was written
            report.error = f"database error: {type(exc).__name__}"
            return report
        report.stored = (report.save.inserted + report.save.updated) if report.save else 0
        return report

    def _select(self, contracts: dict[str, ContractInfo], symbols: list[str] | None, run: _Run,
                report: CurrentReport) -> list[str]:
        if symbols:
            wanted = list(dict.fromkeys(s.strip().upper() for s in symbols))
            report.not_eligible = [s for s in wanted if s not in contracts]
            return [s for s in wanted if s in contracts][: self._s.derivatives_max_symbols]
        try:
            run.spend()
            tickers = self._adapter.fetch_tickers()
        except ExchangeError as exc:
            logger.warning("Tickers unavailable (%s): instruments taken alphabetically", exc.category.value)
            report.liquidity_order = False
            return sorted(contracts)[: self._s.derivatives_max_symbols]

        def turnover(sym: str) -> float:
            t = tickers.get(sym)
            return float(t.volume_24h_base * t.last_price) if t is not None else -1.0

        return sorted(contracts, key=lambda s: (-turnover(s), s))[: self._s.derivatives_max_symbols]

    # ------------------------------------------------------------ history

    def backfill(self, symbols: Iterable[str], start: datetime, end: datetime) -> list[BackfillReport]:
        """Settled funding of each symbol with funding_time in [start, end] (inclusive), bounded by
        AFA_DERIVATIVES_HISTORY_MAX_DAYS and one shared request budget (AFA_DERIVATIVES_BACKFILL_MAX_REQUESTS)."""
        self._check_enabled()
        symbols = list(dict.fromkeys(s.strip().upper() for s in symbols))
        if not symbols:
            raise ValueError("at least one symbol is required")
        if len(symbols) > self._s.derivatives_max_symbols:
            raise ValueError(f"at most {self._s.derivatives_max_symbols} symbols per backfill")
        return self._guarded(lambda token: self._backfill_all(symbols, start, end))

    def _backfill_all(self, symbols: list[str], start: datetime, end: datetime) -> list[BackfillReport]:
        now = self._clock()
        start, end = _utc(start, "start"), _utc(end, "end")
        floor = now - timedelta(days=self._s.derivatives_history_max_days)
        start, end = max(start, floor), min(end, now)
        if start > end:
            raise ValueError("start must not be after end (after clamping to the history limit and now)")
        run = _Run(self._s.derivatives_backfill_max_requests, self._s.derivatives_max_consecutive_failures)
        reports = []
        for symbol in symbols:
            report = BackfillReport(symbol=symbol, start=start, end=end)
            reports.append(report)
            if run.stopped:
                report.stopped = run.stopped
                continue
            before = run.requests
            try:
                self._backfill_one(symbol, start, end, run, report)
                run.ok()
            except (BudgetExhausted, OperationCancelled) as exc:
                report.stopped = run.stopped or getattr(exc, "reason", "cancelled")
                run.stopped = report.stopped
            except ExchangeError as exc:
                report.error = f"exchange error: {exc.category.value}"
                run.failed(exc)
            except SQLAlchemyError as exc:  # nothing of this instrument was written (atomic save)
                report.error = f"database error: {type(exc).__name__}"
                run.stopped = report.stopped = "database_error"
            report.requests = run.requests - before
        return reports

    def _backfill_one(self, symbol: str, start: datetime, end: datetime, run: _Run, report: BackfillReport) -> None:
        grace = finality_grace(self._s)
        rows: dict[datetime, FundingRateSettlement] = {}
        cursor = end + timedelta(milliseconds=1)  # 'after' is exclusive: include a settlement exactly at end
        while True:
            run.spend()
            page = self._adapter.fetch_funding_rate_history(symbol, after=cursor)
            report.pages += 1
            report.fetched += len(page)
            if not page:
                report.reached_history_start = True
                break
            times = [r.funding_time for r in page]
            if max(times) >= cursor:  # guards against an endless loop on a misbehaving cursor
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "funding history page is not older than its cursor")
            for r in page:
                rows.setdefault(r.funding_time, r)
            oldest = min(times)
            if oldest < start:
                break  # the settlement before the range is known -> every in-range row gets its interval
            cursor = oldest
        received = self._clock()
        ordered = sorted(rows.values(), key=lambda r: r.funding_time)
        report.oldest_available = ordered[0].funding_time if ordered else None
        records = []
        for i, item in enumerate(ordered):
            if not start <= item.funding_time <= end:
                continue
            report.in_range += 1
            if item.funding_time + grace > received:
                report.skipped_too_recent += 1  # not safely final yet; a later run stores it
                continue
            prev = ordered[i - 1].funding_time if i > 0 else None
            interval = int((item.funding_time - prev).total_seconds()) if prev is not None else None
            try:
                records.append(settled_record(item, received, grace, interval))
            except (TimingError, UnitError, ValueError, TypeError) as exc:
                report.invalid[item.funding_time.isoformat()] = str(exc)[:200]
                continue
            if interval is None:
                report.interval_unknown += 1
        report.save = self._repo.save(records) if records else None


# ------------------------------------------------------------------ record builders


_RATE_COLUMN = DerivativeFundingRate.__table__.c.rate.type


def _storable(value: Any, what: str) -> Any:
    """The rate must fit the column exactly (NUMERIC(38, 18)); otherwise the row is rejected on its own
    instead of failing the whole atomic save."""
    if value is not None:
        try:
            fit_decimal(value, _RATE_COLUMN.precision, _RATE_COLUMN.scale)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{what}: {exc}") from None
    return value


def estimate_record(snap: FundingRateSnapshot, received_at: datetime) -> FundingRateRecord:
    """Exchange current view -> 'estimate' record (predicted rate for snap.funding_time)."""
    _storable(snap.rate, "fundingRate")
    interval = None
    if snap.prev_funding_time is not None and snap.funding_time > snap.prev_funding_time:
        interval = int((snap.funding_time - snap.prev_funding_time).total_seconds())
    return FundingRateRecord(
        exchange=snap.exchange, symbol=snap.symbol, source=snap.source,
        timing=Timing.point(snap.ts, received_at),
        kind=FundingKind.ESTIMATE, funding_time=snap.funding_time, rate=fraction(snap.rate),
        realized_rate=None, interval_seconds=interval, method=snap.method,
    )


def settled_record(item: FundingRateSettlement, received_at: datetime, grace: timedelta,
                   interval_seconds: int | None) -> FundingRateRecord:
    """History entry -> 'settled' record, usable from funding_time + grace."""
    _storable(item.rate, "fundingRate")
    _storable(item.realized_rate, "realizedRate")
    timing = Timing(event_time=item.funding_time, available_at=item.funding_time + grace, received_at=received_at)
    return FundingRateRecord(
        exchange=item.exchange, symbol=item.symbol, source=item.source, timing=timing,
        kind=FundingKind.SETTLED, funding_time=item.funding_time, rate=fraction(item.rate),
        realized_rate=fraction(item.realized_rate) if item.realized_rate is not None else None,
        interval_seconds=interval_seconds, method=item.method,
    )


def _eligible(contract: ContractInfo) -> bool:
    return contract_rejection_reason(contract) is None and contract.symbol.endswith("-USDT-SWAP")


def _utc(value: datetime, what: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what} must be a timezone-aware datetime")
    return value.astimezone(UTC)



# ------------------------------------------------------------------ read side (API / CLI)


def funding_view(repo: DerivativesRepository, settings: Settings, *, exchange: str, symbol: str, kind: str,
                 as_of: datetime, start: datetime | None = None, end: datetime | None = None,
                 limit: int = 200, zscore: float = 3.0) -> dict[str, Any]:
    """Stored funding of one instrument as known at ``as_of``: rows, statistics and freshness.
    Reads the database only (no exchange request)."""
    from app.derivatives.freshness import Metric, assess, max_age_seconds
    from app.derivatives.funding_analytics import points_from_rows, summarize

    kind = FundingKind(kind).value
    rows = repo.query("funding", exchange=exchange, symbol=symbol, as_of=as_of, start=start, end=end,
                      filters={"kind": kind})
    value_field = "realized_rate" if kind == FundingKind.SETTLED.value else "rate"
    points, missing = points_from_rows(rows, field=value_field)
    latest = rows[-1] if rows else None
    max_age = max_age_seconds(settings, Metric.FUNDING)
    if kind == FundingKind.SETTLED.value:
        # A settled series is stale only after its own funding interval plus the threshold. The interval is
        # taken from the data (latest row, else the longest known one); unknown -> no allowance (strict).
        known = [r.interval_seconds for r in rows if r.interval_seconds]
        interval = (latest.interval_seconds if latest is not None and latest.interval_seconds else None) \
            or (max(known) if known else 0)
        max_age = max_age + interval
    fresh = assess(as_of=as_of, max_age_seconds=max_age,
                   latest_event_time=latest.event_time if latest is not None else None,
                   latest_available_at=latest.available_at if latest is not None else None)
    return {
        "exchange": exchange, "symbol": symbol, "kind": kind, "as_of": as_of,
        "value_field": value_field, "rows_without_value": missing,
        "freshness": fresh.as_dict(),
        "summary": summarize(points, zscore=zscore),
        "rows": [_row_dict(r) for r in rows[-limit:]],
        "meaning": "descriptive funding data as published by the exchange; not a signal or a forecast",
    }


def _row_dict(r: Any) -> dict[str, Any]:
    return {"kind": r.kind, "funding_time": r.funding_time, "rate": r.rate, "realized_rate": r.realized_rate,
            "interval_seconds": r.interval_seconds, "method": r.method, "event_time": r.event_time,
            "available_at": r.available_at, "received_at": r.received_at, "source": r.source}
