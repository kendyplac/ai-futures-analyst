"""Open-interest collector (Stage 7.2): OKX public REST -> validated records -> derivatives repository.

Both paths are one-shot (nothing runs on import, nothing is scheduled) and need
AFA_DERIVATIVES_ENABLED=true:

* ``collect_current`` - ``GET /api/v5/public/open-interest?instType=SWAP``: every SWAP's current
  open interest in ONE request (+ the instrument list, + tickers when no symbols are given).
  Stored as point snapshots (period 0, source ``okx_rest_open_interest``), event/available = the
  exchange ``ts``.
* ``backfill`` - ``GET /api/v5/rubik/stat/contracts/open-interest-history`` per instrument and
  period (newest first, ``end`` exclusive cursor, at most 100 bars per request; OKX keeps the latest
  1,440 bars per period). Stored as interval records (source ``okx_rubik_oi_<period>``): a bar is
  final only once received at least the finality grace after its end, otherwise provisional
  (replaced later, hidden from reads by default). Verified 2026-11-28: the newest bar is still open
  and already holds the latest value - it must not be used at its start time.

Units are stored exactly as the exchange published them, never converted into each other:
``oi`` -> contracts, ``oiCcy`` -> coin (currency = the contract's base coin, linear contracts only),
``oiUsd`` -> USD notional (the exchange's own value, currency "USD"). A missing field stays NULL; an
instrument without any value is reported, never stored as zero. A CALCULATED coin amount
(contracts x ctVal x ctMult from the live instrument list) is only used as a labelled consistency
check in the run report - it is never stored in place of the exchange value.

Limits per run (shared with Stage 7.1): request budget, circuit breaker, job timeout through the
shared CancelToken-aware HTTP layer (rate limiter, retries with backoff, request timeout), sequential
requests, per-instrument atomic and idempotent saves. No orders, no signals.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.database.models import DerivativeOpenInterest
from app.database.types import canonical_decimal, fit_decimal
from app.derivatives.collecting import (
    BudgetExhausted,
    RunLimits,
    check_enabled,
    eligible_usdt_perpetual,
    run_with_timeout,
    select_instruments,
    utc_arg,
)
from app.derivatives.models import OpenInterestRecord, Timing, TimingError, finality_grace
from app.derivatives.repository import DerivativesRepository
from app.derivatives.units import ContractSize, UnitError, coin, contracts, contracts_to_size_ccy, rounded, usd_notional
from app.market_data.cancellation import OperationCancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import ContractInfo, OpenInterestBucket, OpenInterestSnapshot

logger = logging.getLogger(__name__)

SOURCE_CURRENT = "okx_rest_open_interest"
HISTORY_SOURCE_PREFIX = "okx_rubik_oi_"
MAX_HISTORY_BARS = 1440  # documented: the endpoint returns the latest 1,440 bars per period


def history_source(period: str) -> str:
    return f"{HISTORY_SOURCE_PREFIX}{period}"


@dataclass
class OICurrentReport:
    received_at: datetime
    requests: int = 0
    instruments_selected: int = 0
    stored: int = 0
    skipped_recent: int = 0  # a stored snapshot is younger than AFA_DERIVATIVES_SNAPSHOT_MIN_INTERVAL_SECONDS
    missing: list[str] = field(default_factory=list)  # selected, absent from the exchange response
    not_eligible: list[str] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)
    coin_unit_withheld: list[str] = field(default_factory=list)  # oiCcy present but its currency unclear
    consistency: dict[str, dict[str, Any]] = field(default_factory=dict)  # CALCULATED checks (not stored)
    liquidity_order: bool = True
    save: Any = None
    stopped: str | None = None
    error: str | None = None


@dataclass
class OIBackfillReport:
    symbol: str
    period: str
    start: datetime
    end: datetime
    requests: int = 0
    pages: int = 0
    fetched: int = 0
    in_range: int = 0
    final: int = 0
    provisional: int = 0
    oldest_available: datetime | None = None
    reached_history_start: bool = False  # the exchange returned no older bar
    coin_unit_withheld: bool = False  # oiCcy present but its currency unclear from the contract metadata
    history_limit_note: str | None = None
    invalid: dict[str, str] = field(default_factory=dict)
    save: Any = None
    stopped: str | None = None
    error: str | None = None


class OpenInterestCollector:
    def __init__(self, settings: Settings, repository: DerivativesRepository, adapter: Any, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._s = settings
        self._repo = repository
        self._adapter = adapter
        self._clock = clock

    # ------------------------------------------------------------ current

    def collect_current(self, symbols: Iterable[str] | None = None) -> OICurrentReport:
        check_enabled(self._s)
        return run_with_timeout(self._s.derivatives_job_timeout_seconds,
                                lambda token: self._collect_current(list(symbols) if symbols else None))

    def _collect_current(self, symbols: list[str] | None) -> OICurrentReport:
        run = RunLimits(self._s.derivatives_request_budget_per_cycle, self._s.derivatives_max_consecutive_failures)
        report = OICurrentReport(received_at=self._clock())
        try:
            run.spend()
            contracts_by = {c.symbol: c for c in self._adapter.list_contracts() if eligible_usdt_perpetual(c)}
            sel = select_instruments(self._adapter, contracts_by, symbols, self._s.derivatives_max_symbols, run)
            report.not_eligible, report.liquidity_order = sel.not_eligible, sel.liquidity_order
            run.spend()
            batch = self._adapter.fetch_open_interest_all()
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
        report.rejected = {k: v for k, v in batch.rejected.items() if k in sel.selected or k.startswith("<row")}
        report.instruments_selected = len(sel.selected)
        min_gap = timedelta(seconds=self._s.derivatives_snapshot_min_interval_seconds)
        records = []
        for symbol in sel.selected:
            snap = by_symbol.get(symbol)
            if snap is None:
                if symbol not in report.rejected:
                    report.missing.append(symbol)  # not in the response: missing, never zero
                continue
            info = contracts_by[symbol]
            coin_ccy = coin_currency(info)
            if snap.coin is not None and coin_ccy is None:
                report.coin_unit_withheld.append(symbol)
            try:
                record = snapshot_record(snap, received, coin_ccy)
            except (TimingError, UnitError, ValueError, TypeError) as exc:
                report.rejected[symbol] = f"invalid: {str(exc)[:200]}"
                continue
            check = coin_consistency(snap.contracts, snap.coin, info)
            if check is not None:
                report.consistency[symbol] = check
            last = self._repo.latest("open_interest", exchange=snap.exchange, symbol=symbol, as_of=received,
                                     filters={"source": SOURCE_CURRENT, "period_seconds": 0})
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

    # ------------------------------------------------------------ history

    def backfill(self, symbols: Iterable[str], period: str, start: datetime, end: datetime) -> list[OIBackfillReport]:
        """Open-interest bars of ``period`` with period_start in [start, end] for each symbol, bounded by
        AFA_DERIVATIVES_HISTORY_MAX_DAYS, the exchange's 1,440-bar window and one shared request budget
        (AFA_DERIVATIVES_BACKFILL_MAX_REQUESTS)."""
        check_enabled(self._s)
        periods = getattr(self._adapter, "OI_HISTORY_PERIODS", {})
        if period not in periods:
            raise ValueError(f"unsupported period {period!r}; supported: {list(periods)}")
        symbols = list(dict.fromkeys(s.strip().upper() for s in symbols))
        if not symbols:
            raise ValueError("at least one symbol is required")
        if len(symbols) > self._s.derivatives_max_symbols:
            raise ValueError(f"at most {self._s.derivatives_max_symbols} symbols per backfill")
        return run_with_timeout(self._s.derivatives_job_timeout_seconds,
                                lambda token: self._backfill_all(symbols, period, periods[period], start, end))

    def _backfill_all(self, symbols: list[str], period: str, seconds: int, start: datetime,
                      end: datetime) -> list[OIBackfillReport]:
        now = self._clock()
        start, end = utc_arg(start, "start"), utc_arg(end, "end")
        floor = max(now - timedelta(days=self._s.derivatives_history_max_days),
                    now - timedelta(seconds=seconds * MAX_HISTORY_BARS))
        note = None
        if start < floor:
            note = (f"start moved from {start.isoformat()} to {floor.isoformat()}: limited by "
                    f"AFA_DERIVATIVES_HISTORY_MAX_DAYS and the exchange's {MAX_HISTORY_BARS}-bar window")
        start, end = max(start, floor), min(end, now)
        if start > end:
            raise ValueError("start must not be after end (after clamping to the history limits and now)")
        run = RunLimits(self._s.derivatives_backfill_max_requests, self._s.derivatives_max_consecutive_failures)
        reports = [OIBackfillReport(symbol=s, period=period, start=start, end=end, history_limit_note=note) for s in symbols]
        try:  # one request: eligibility and the coin currency come from the live instrument list
            run.spend()
            contracts_by = {c.symbol: c for c in self._adapter.list_contracts() if eligible_usdt_perpetual(c)}
        except (BudgetExhausted, OperationCancelled) as exc:
            for r in reports:
                r.stopped = run.stopped or getattr(exc, "reason", "cancelled")
            return reports
        except ExchangeError as exc:
            for r in reports:
                r.error = f"exchange error: {exc.category.value}"
            return reports
        reports[0].requests = 1
        for report in reports:
            symbol = report.symbol
            if symbol not in contracts_by:
                report.error = "not_eligible: not an active USDT-margined crypto perpetual"
                continue
            if run.stopped:
                report.stopped = run.stopped
                continue
            before = run.requests
            try:
                self._backfill_one(symbol, period, start, end, run, report, contracts_by[symbol])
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
            report.requests += run.requests - before
        return reports

    def _backfill_one(self, symbol: str, period: str, start: datetime, end: datetime, run: RunLimits,
                      report: OIBackfillReport, info: ContractInfo) -> None:
        grace = finality_grace(self._s)
        coin_ccy = coin_currency(info)
        bars: dict[datetime, OpenInterestBucket] = {}
        cursor = end + timedelta(milliseconds=1)  # 'end' is exclusive: include a bar starting exactly at end
        while True:
            run.spend()
            page = self._adapter.fetch_open_interest_history(symbol, period, end=cursor)
            report.pages += 1
            report.fetched += len(page)
            if not page:
                report.reached_history_start = True
                break
            times = [b.period_start for b in page]
            if max(times) >= cursor:  # guards against an endless loop on a misbehaving cursor
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "open interest page is not older than its cursor")
            for b in page:
                bars.setdefault(b.period_start, b)
            oldest = min(times)
            if oldest <= start:
                break
            cursor = oldest
        received = self._clock()
        report.oldest_available = min(bars) if bars else None
        records = []
        for bar in sorted(bars.values(), key=lambda b: b.period_start):
            if not start <= bar.period_start <= end:
                continue
            report.in_range += 1
            if bar.coin is not None and coin_ccy is None:
                report.coin_unit_withheld = True
            try:
                record = bucket_record(bar, received, grace, coin_ccy)
            except (TimingError, UnitError, ValueError, TypeError) as exc:
                report.invalid[bar.period_start.isoformat()] = str(exc)[:200]
                continue
            records.append(record)
            if record.timing.is_final:
                report.final += 1
            else:
                report.provisional += 1
        report.save = self._repo.save(records) if records else None


# ------------------------------------------------------------------ record builders and checks


_COLUMNS = DerivativeOpenInterest.__table__.c


def _storable(value: Decimal | None, column: str) -> Decimal | None:
    """The value must fit its column exactly (NUMERIC(38, 18)); otherwise the row is rejected on its own."""
    if value is not None:
        typ = _COLUMNS[column].type
        try:
            fit_decimal(value, typ.precision, typ.scale)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{column}: {exc}") from None
    return value


def coin_currency(info: ContractInfo) -> str | None:
    """The currency of OKX ``oiCcy`` for a linear USDT perpetual: the base coin. Returned only when the
    contract metadata agree (linear, contract value in the base coin); otherwise None (not guessed)."""
    if info.contract_kind not in (None, "linear"):
        return None
    if info.contract_value_ccy is not None and info.contract_value_ccy.upper() != info.base_asset.upper():
        return None
    return info.base_asset.upper() or None


def _quantities(c: Decimal | None, k: Decimal | None, u: Decimal | None, coin_ccy: str | None) -> dict[str, Any]:
    return {
        "oi_contracts": contracts(_storable(c, "oi_contracts")) if c is not None else None,
        "oi_coin": coin(_storable(k, "oi_coin"), coin_ccy) if k is not None and coin_ccy else None,
        "oi_usd": usd_notional(_storable(u, "oi_usd"), "USD") if u is not None else None,
    }


def snapshot_record(snap: OpenInterestSnapshot, received_at: datetime, coin_ccy: str | None) -> OpenInterestRecord:
    return OpenInterestRecord(snap.exchange, snap.symbol, snap.source, Timing.point(snap.ts, received_at),
                              **_quantities(snap.contracts, snap.coin, snap.usd, coin_ccy))


def bucket_record(bar: OpenInterestBucket, received_at: datetime, grace: timedelta,
                  coin_ccy: str | None) -> OpenInterestRecord:
    timing = Timing.interval(bar.period_start, bar.period_start + timedelta(seconds=bar.period_seconds),
                             received_at, finality_grace=grace)
    return OpenInterestRecord(bar.exchange, bar.symbol, bar.source, timing,
                              **_quantities(bar.contracts, bar.coin, bar.usd, coin_ccy))


def coin_consistency(oi_contracts: Decimal | None, oi_coin: Decimal | None, info: ContractInfo) -> dict[str, Any] | None:
    """CALCULATED check (never stored): contracts x ctVal x ctMult vs the exchange's oiCcy."""
    if oi_contracts is None or oi_coin is None:
        return None
    try:
        size = ContractSize.from_contract_info(info)
        calc = contracts_to_size_ccy(contracts(oi_contracts), size)
    except UnitError:
        return None  # contract metadata missing: nothing is calculated
    if calc.currency != (coin_currency(info) or ""):
        return None
    deviation = None if oi_coin == 0 else canonical_decimal(rounded(lambda: (calc.value - oi_coin) / oi_coin * 100))
    return {"calculated_coin": canonical_decimal(calc.value), "exchange_coin": oi_coin, "currency": calc.currency,
            "deviation_percent": deviation, "label": "calculated: contracts x ctVal x ctMult (not stored)"}


# ------------------------------------------------------------------ read side (API / CLI)


def open_interest_view(repo: DerivativesRepository, settings: Settings, *, exchange: str, symbol: str,
                       source: str, period_seconds: int, as_of: datetime, start: datetime | None = None,
                       end: datetime | None = None, limit: int = 200, units: tuple[str, ...] = ("contracts", "coin", "usd"),
                       zscore: float = 3.0, include_provisional: bool = False) -> dict[str, Any]:
    """Stored open interest of ONE series (source + period) of one instrument as known at ``as_of``:
    rows, analytics and freshness. Reads the database only."""
    from app.derivatives.freshness import Metric, assess, max_age_seconds
    from app.derivatives.open_interest_analytics import analyze, row_points

    rows = repo.query("open_interest", exchange=exchange, symbol=symbol, as_of=as_of, start=start, end=end,
                      filters={"source": source, "period_seconds": period_seconds}, include_provisional=include_provisional)
    final_rows = [r for r in rows if r.is_final]
    latest = final_rows[-1] if final_rows else None
    max_age = max_age_seconds(settings, Metric.OPEN_INTEREST)
    if period_seconds:  # a final bar is only stored after its end + grace
        max_age += period_seconds + int(finality_grace(settings).total_seconds())
    fresh = assess(as_of=as_of, max_age_seconds=max_age,
                   latest_event_time=latest.event_time if latest is not None else None,
                   latest_available_at=latest.available_at if latest is not None else None)
    return {
        "exchange": exchange, "symbol": symbol, "source": source, "period_seconds": period_seconds, "as_of": as_of,
        "freshness": fresh.as_dict(),
        "analytics": analyze(row_points(final_rows), period_seconds=period_seconds, units=units, zscore=zscore),
        "rows": [_row_dict(r, units) for r in rows[-limit:]],
        "meaning": "descriptive open interest as published by the exchange; not a signal, a forecast or a "
                   "bullish/bearish reading",
    }


def _row_dict(r: Any, units: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {"slot_time": r.slot_time, "event_time": r.event_time, "period_start": r.period_start,
                           "period_end": r.period_end, "available_at": r.available_at, "received_at": r.received_at,
                           "is_final": r.is_final, "source": r.source}
    if "contracts" in units:
        out["oi_contracts"] = r.oi_contracts
    if "coin" in units:
        out["oi_coin"], out["oi_coin_ccy"] = r.oi_coin, r.oi_coin_ccy
    if "usd" in units:
        out["oi_usd"], out["oi_usd_ccy"] = r.oi_usd, r.oi_usd_ccy
    return out
