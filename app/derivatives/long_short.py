"""Long/short ratio collector (Stage 7.3): OKX public Rubik REST -> validated records -> repository.

Four DIFFERENT statistics, each its own series and never combined (verified against the OKX docs and
live responses, 2026-11-28):

=================== ======================================================= ========== ======================
dataset             OKX endpoint (``/api/v5/rubik/stat/contracts/...``)      scope      metric
=================== ======================================================= ========== ======================
accounts            ``long-short-account-ratio-contract?instId=``            instrument accounts
top_accounts        ``long-short-account-ratio-contract-top-trader?instId=`` instrument top_trader_accounts
top_positions       ``long-short-position-ratio-contract-top-trader?instId=`` instrument top_trader_positions
currency_accounts   ``long-short-account-ratio?ccy=``                        currency   accounts
=================== ======================================================= ========== ======================

* ``accounts``: accounts net long / accounts net short on ONE contract (all traders). A count of
  accounts, not position size or capital.
* ``top_accounts``: the same account ratio among OKX's top 5 % traders by open position value.
* ``top_positions``: long position size / short position size of those top 5 % traders. A size
  ratio, not a number of accounts.
* ``currency_accounts``: users net long vs net short across OKX's expiry and perpetual futures of one
  currency (``symbol`` = the coin, e.g. "BTC"). It aggregates contracts: not one swap, not market-wide.

Every series is (scope, symbol, metric, source, period); the source names the endpoint AND the bar size
(``okx_rubik_ls_<tag>_<period>``), so 1D (UTC+8) and 1Dutc never mix. The exchange ratio is stored
exactly as published (dimensionless, NOT percent); a missing, negative or oversized value is rejected
on its own and never replaced. Each bar is an interval record: final only once received at least the
finality grace after its end; the newest bar is still open (its value changes - verified live) and is
stored provisional (hidden from reads by default, replaced later).

Both paths are one-shot (nothing on import, nothing scheduled) and need AFA_DERIVATIVES_ENABLED=true.
Limits per run (shared with Stage 7.1/7.2 via collecting.py): request budget, circuit breaker, job
timeout through the CancelToken-aware HTTP layer (rate limiter - these endpoints are weighted so at most
~4 requests per 2 s go out -, retries with backoff, request timeout), sequential requests, atomic and
idempotent saves per series. No orders, no signals.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.database.models import DerivativeLongShortRatio
from app.database.types import fit_decimal
from app.derivatives.collecting import (
    BudgetExhausted,
    RunLimits,
    Selection,
    check_enabled,
    eligible_usdt_perpetual,
    run_with_timeout,
    select_instruments,
    utc_arg,
)
from app.derivatives.models import (
    LongShortMetric,
    LongShortRatioRecord,
    RatioScope,
    Timing,
    TimingError,
    finality_grace,
)
from app.derivatives.repository import DerivativesRepository
from app.derivatives.units import UnitError, ratio
from app.market_data.cancellation import OperationCancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.models import ContractInfo, LongShortBucket
from app.market_data.okx import LS_SOURCE_TAGS, OkxSwapAdapter

logger = logging.getLogger(__name__)

MAX_HISTORY_BARS = 1440  # documented for the contract endpoints: the latest 1,440 bars per period


@dataclass(frozen=True, slots=True)
class LSDataset:
    name: str
    scope: RatioScope
    metric: LongShortMetric
    measures: str


DATASETS: dict[str, LSDataset] = {
    "accounts": LSDataset(
        "accounts", RatioScope.INSTRUMENT, LongShortMetric.ACCOUNTS,
        "accounts with net long positions / accounts with net short positions on this contract (all OKX "
        "traders); counts accounts, not position size or capital"),
    "top_accounts": LSDataset(
        "top_accounts", RatioScope.INSTRUMENT, LongShortMetric.TOP_TRADER_ACCOUNTS,
        "the same account ratio among OKX's top 5% traders by open position value on this contract; not all "
        "traders"),
    "top_positions": LSDataset(
        "top_positions", RatioScope.INSTRUMENT, LongShortMetric.TOP_TRADER_POSITIONS,
        "long position size / short position size of OKX's top 5% traders by open position value on this "
        "contract; a size ratio, not a number of accounts"),
    "currency_accounts": LSDataset(
        "currency_accounts", RatioScope.CURRENCY, LongShortMetric.ACCOUNTS,
        "users with net long vs net short positions across OKX expiry and perpetual futures of this "
        "currency; aggregates contracts - not one swap and not market-wide"),
}
INSTRUMENT_DATASETS = ("accounts", "top_accounts", "top_positions")


def series_source(dataset: str, period: str) -> str:
    return f"okx_rubik_ls_{LS_SOURCE_TAGS[dataset]}_{period}"


def dataset_periods(dataset: str) -> dict[str, int]:
    """The bar sizes OKX accepts for ``dataset`` (they differ: the currency endpoint has 5m/1H/1D only)."""
    if dataset not in DATASETS:
        raise ValueError(f"unknown dataset {dataset!r}; supported: {list(DATASETS)}")
    return OkxSwapAdapter.LS_CURRENCY_PERIODS if dataset == "currency_accounts" else OkxSwapAdapter.LS_CONTRACT_PERIODS


def parse_datasets(names: Iterable[str] | None) -> tuple[str, ...]:
    chosen = tuple(dict.fromkeys(n.strip().lower() for n in (names or DATASETS) if n.strip()))
    bad = [n for n in chosen if n not in DATASETS]
    if bad or not chosen:
        raise ValueError(f"datasets must be a non-empty subset of {list(DATASETS)}")
    return chosen


@dataclass
class LSSeriesReport:
    symbol: str  # instrument id, or the currency for currency_accounts
    dataset: str
    scope: str
    metric: str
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
    reached_history_start: bool = False  # the exchange returned nothing older (or its window ends here)
    history_limit_note: str | None = None
    invalid: dict[str, str] = field(default_factory=dict)
    save: Any = None
    stopped: str | None = None
    error: str | None = None


@dataclass
class LSRunReport:
    period: str
    datasets: list[str]
    requests: int = 0
    not_eligible: list[str] = field(default_factory=list)
    liquidity_order: bool = True
    series: list[LSSeriesReport] = field(default_factory=list)
    stopped: str | None = None
    error: str | None = None


class LongShortCollector:
    def __init__(self, settings: Settings, repository: DerivativesRepository, adapter: Any, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._s = settings
        self._repo = repository
        self._adapter = adapter
        self._clock = clock

    # ------------------------------------------------------------ public

    def collect_current(self, symbols: Iterable[str] | None = None, datasets: Iterable[str] | None = None,
                        period: str = "5m", currencies: Iterable[str] | None = None) -> LSRunReport:
        """The newest bars of each selected series: the last two periods plus the finality grace, i.e. the
        newest FINAL bar and the more recent provisional ones (the open bar, and a just-closed bar still
        inside the grace). Instruments: ``symbols``, else AFA_DERIVATIVES_LONG_SHORT_SYMBOLS, else
        the most liquid up to AFA_DERIVATIVES_LONG_SHORT_MAX_SYMBOLS. Currencies: ``currencies``, else the
        base coins of the selected instruments."""
        check_enabled(self._s)
        chosen = self._check(datasets, period)
        wanted = _upper(symbols) or list(self._s.derivatives_long_short_symbols) or None
        ccys = _upper(currencies)
        return run_with_timeout(self._s.derivatives_job_timeout_seconds,
                                lambda token: self._run(wanted, ccys, chosen, period, None, None, current=True))

    def backfill(self, symbols: Iterable[str] | None, datasets: Iterable[str] | None, period: str,
                 start: datetime, end: datetime, currencies: Iterable[str] | None = None) -> LSRunReport:
        """Bars of ``period`` with period_start in [start, end], bounded by AFA_DERIVATIVES_HISTORY_MAX_DAYS,
        each endpoint's own history limit and one shared request budget (AFA_DERIVATIVES_BACKFILL_MAX_REQUESTS)."""
        check_enabled(self._s)
        chosen = self._check(datasets, period)
        wanted, ccys = _upper(symbols), _upper(currencies)
        if not wanted and not ccys:
            raise ValueError("at least one symbol (or currency) is required")
        if len(wanted) > self._s.derivatives_long_short_max_symbols or len(ccys) > self._s.derivatives_long_short_max_symbols:
            raise ValueError(f"at most {self._s.derivatives_long_short_max_symbols} symbols per backfill")
        start, end = utc_arg(start, "start"), utc_arg(end, "end")
        if start > end:
            raise ValueError("start must not be after end")
        return run_with_timeout(self._s.derivatives_job_timeout_seconds,
                                lambda token: self._run(wanted or None, ccys, chosen, period, start, end, current=False))

    # ------------------------------------------------------------ internals

    def _check(self, datasets: Iterable[str] | None, period: str) -> tuple[str, ...]:
        chosen = parse_datasets(datasets)
        for name in chosen:
            periods = dataset_periods(name)
            if period not in periods:
                raise ValueError(f"unsupported period {period!r} for {name}; supported: {list(periods)}")
        return chosen

    def _run(self, symbols: list[str] | None, currencies: list[str], datasets: tuple[str, ...], period: str,
             start: datetime | None, end: datetime | None, *, current: bool) -> LSRunReport:
        now = self._clock()
        seconds = dataset_periods(datasets[0])[period]
        budget = self._s.derivatives_request_budget_per_cycle if current else self._s.derivatives_backfill_max_requests
        run = RunLimits(budget, self._s.derivatives_max_consecutive_failures)
        report = LSRunReport(period=period, datasets=list(datasets))
        if current:  # two periods plus the finality grace: always includes the newest FINAL bar (+ open ones)
            start, end = now - timedelta(seconds=2 * seconds) - finality_grace(self._s), now
        try:  # eligibility (and the currencies that have an eligible perpetual) from the live instrument list
            run.spend()
            contracts_by = {c.symbol: c for c in self._adapter.list_contracts() if eligible_usdt_perpetual(c)}
            if symbols or current:  # explicit symbols, or (current only) the most liquid
                sel = select_instruments(self._adapter, contracts_by, symbols, self._s.derivatives_long_short_max_symbols, run)
            else:  # a currency-only backfill selects no instruments
                sel = Selection([], [], True)
        except (BudgetExhausted, OperationCancelled) as exc:
            report.stopped, report.requests = run.stopped or getattr(exc, "reason", "cancelled"), run.requests
            return report
        except ExchangeError as exc:
            report.error, report.requests = f"exchange error: {exc.category.value}", run.requests
            return report
        report.not_eligible, report.liquidity_order = sel.not_eligible, sel.liquidity_order
        bases = {_base(contracts_by[s]) for s in contracts_by}
        ccys = currencies or list(dict.fromkeys(_base(contracts_by[s]) for s in sel.selected))
        if "currency_accounts" in datasets:
            report.not_eligible += [c for c in ccys if c not in bases]
        series = [(s, d) for s in sel.selected for d in datasets if d in INSTRUMENT_DATASETS]
        if "currency_accounts" in datasets:
            series += [(c, "currency_accounts") for c in ccys if c in bases]
        for symbol, dataset in series:
            spec = DATASETS[dataset]
            r = LSSeriesReport(symbol, dataset, spec.scope.value, spec.metric.value, period, start, end)
            report.series.append(r)
            if run.stopped:
                r.stopped = run.stopped
                continue
            before = run.requests
            try:
                self._series(symbol, dataset, period, now, run, r)
                run.ok()
            except (BudgetExhausted, OperationCancelled) as exc:
                r.stopped = run.stopped or getattr(exc, "reason", "cancelled")
                run.stopped = r.stopped
            except ExchangeError as exc:
                r.error = f"exchange error: {exc.category.value}" + (f" ({exc.detail})" if exc.detail else "")
                run.failed(exc)
            except SQLAlchemyError as exc:  # nothing of this series was written (atomic save)
                r.error = f"database error: {type(exc).__name__}"
                run.stopped = r.stopped = "database_error"
            r.requests = run.requests - before
        report.requests = run.requests
        report.stopped = run.stopped
        return report

    def _series(self, symbol: str, dataset: str, period: str, now: datetime, run: RunLimits,
                report: LSSeriesReport) -> None:
        seconds = dataset_periods(dataset)[period]
        step = timedelta(seconds=seconds)
        if dataset == "currency_accounts":  # a fixed window back from now, served in one response
            floor = now - timedelta(days=OkxSwapAdapter.LS_CURRENCY_WINDOW_DAYS[period]) + step
            limit_text = f"the currency endpoint's {OkxSwapAdapter.LS_CURRENCY_WINDOW_DAYS[period]}-day window for {period}"
        else:
            floor = now - step * MAX_HISTORY_BARS
            limit_text = f"the exchange's {MAX_HISTORY_BARS}-bar window"
        floor = max(floor, now - timedelta(days=self._s.derivatives_history_max_days))
        if report.start < floor:
            report.history_limit_note = (f"start moved from {report.start.isoformat()} to {floor.isoformat()}: "
                                         f"limited by AFA_DERIVATIVES_HISTORY_MAX_DAYS and {limit_text}")
            report.start = floor
        report.end = min(report.end, now)
        if report.start > report.end:
            report.error = "range is outside the available history"
            return
        bars = (self._currency_bars if dataset == "currency_accounts" else self._contract_bars)(
            symbol, dataset, period, report, run, step)
        received = self._clock()
        report.oldest_available = min(bars) if bars else None
        grace = finality_grace(self._s)
        spec = DATASETS[dataset]
        records = []
        for bar in sorted(bars.values(), key=lambda b: b.period_start):
            if not report.start <= bar.period_start <= report.end:
                continue
            report.in_range += 1
            try:
                record = ratio_record(bar, received, grace, spec)
            except (TimingError, UnitError, ValueError, TypeError) as exc:
                report.invalid[bar.period_start.isoformat()] = str(exc)[:200]
                continue
            records.append(record)
            if record.timing.is_final:
                report.final += 1
            else:
                report.provisional += 1
        report.save = self._repo.save(records) if records else None

    def _contract_bars(self, symbol: str, dataset: str, period: str, report: LSSeriesReport, run: RunLimits,
                       step: timedelta) -> dict[datetime, LongShortBucket]:
        bars: dict[datetime, LongShortBucket] = {}
        need = int((report.end - report.start) / step) + 2  # small pages for small ranges
        limit = max(1, min(OkxSwapAdapter.LS_MAX_LIMIT, need))
        cursor = report.end + timedelta(milliseconds=1)  # 'end' is exclusive: include a bar starting at end
        while True:
            run.spend()
            page = self._adapter.fetch_long_short_history(dataset, symbol, period, end=cursor, limit=limit)
            report.pages += 1
            report.fetched += len(page)
            if not page:
                report.reached_history_start = True
                break
            times = [b.period_start for b in page]
            if max(times) >= cursor:  # a misbehaving cursor cannot loop forever
                raise ExchangeError(FailureCategory.MALFORMED_RESPONSE, "long/short page is not older than its cursor")
            for b in page:
                bars.setdefault(b.period_start, b)
            oldest = min(times)
            if oldest <= report.start:
                break
            cursor = oldest
            limit = OkxSwapAdapter.LS_MAX_LIMIT
        return bars

    def _currency_bars(self, symbol: str, dataset: str, period: str, report: LSSeriesReport, run: RunLimits,
                       step: timedelta) -> dict[datetime, LongShortBucket]:
        now = self._clock()
        run.spend()
        # begin / end are INCLUSIVE here and must lie inside the window; omitted at the window edges
        page = self._adapter.fetch_long_short_history(
            dataset, symbol, period, begin=report.start if report.start > now - timedelta(
                days=OkxSwapAdapter.LS_CURRENCY_WINDOW_DAYS[period]) + step else None,
            end=report.end if report.end < now - step else None)
        report.pages, report.fetched = 1, len(page)
        bars = {b.period_start: b for b in page}
        if not bars or min(bars) > report.start:
            report.reached_history_start = True
        return bars


# ------------------------------------------------------------------ record builder


_RATIO_COLUMN = DerivativeLongShortRatio.__table__.c["ratio"].type


def ratio_record(bar: LongShortBucket, received_at: datetime, grace: timedelta, spec: LSDataset) -> LongShortRatioRecord:
    if bar.ratio is None:
        raise ValueError("missing ratio (not stored, never replaced by 0)")
    try:
        fit_decimal(bar.ratio, _RATIO_COLUMN.precision, _RATIO_COLUMN.scale)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"ratio: {exc}") from None
    timing = Timing.interval(bar.period_start, bar.period_start + timedelta(seconds=bar.period_seconds),
                             received_at, finality_grace=grace)
    return LongShortRatioRecord(bar.exchange, bar.symbol, bar.source, timing, scope=spec.scope, metric=spec.metric,
                                ratio=ratio(bar.ratio))


def _upper(values: Iterable[str] | None) -> list[str]:
    return list(dict.fromkeys(v.strip().upper() for v in (values or []) if v and v.strip()))


def _base(info: ContractInfo) -> str:
    return info.base_asset.upper()


# ------------------------------------------------------------------ read side (API / CLI)


def long_short_view(repo: DerivativesRepository, settings: Settings, *, exchange: str, symbol: str, dataset: str,
                    period: str, as_of: datetime, start: datetime | None = None, end: datetime | None = None,
                    limit: int = 200, zscore: float = 3.0, include_provisional: bool = False) -> dict[str, Any]:
    """Stored ratios of ONE series (dataset + period) of one instrument / currency as known at ``as_of``:
    rows, analytics and freshness. Reads the database only."""
    from app.derivatives.freshness import Metric, assess, max_age_seconds
    from app.derivatives.long_short_analytics import LSPoint, analyze

    seconds = dataset_periods(dataset).get(period)
    if seconds is None:
        raise ValueError(f"unsupported period {period!r} for {dataset}; supported: {list(dataset_periods(dataset))}")
    spec = DATASETS[dataset]
    source = series_source(dataset, period)
    rows = repo.query("long_short", exchange=exchange, symbol=symbol, as_of=as_of, start=start, end=end,
                      filters={"scope": spec.scope.value, "metric": spec.metric.value, "source": source,
                               "period_seconds": seconds}, include_provisional=include_provisional)
    final_rows = [r for r in rows if r.is_final]
    latest = final_rows[-1] if final_rows else None
    max_age = max_age_seconds(settings, Metric.LONG_SHORT) + seconds + int(finality_grace(settings).total_seconds())
    fresh = assess(as_of=as_of, max_age_seconds=max_age,
                   latest_event_time=latest.event_time if latest is not None else None,
                   latest_available_at=latest.available_at if latest is not None else None)
    points = [LSPoint(r.slot_time, r.ratio) for r in final_rows]
    return {
        "exchange": exchange, "symbol": symbol, "dataset": dataset, "scope": spec.scope.value,
        "metric": spec.metric.value, "measures": spec.measures, "source": source, "period": period,
        "period_seconds": seconds, "as_of": as_of, "freshness": fresh.as_dict(),
        "analytics": analyze(points, period_seconds=seconds, dataset=dataset, zscore=zscore),
        "rows": [{"slot_time": r.slot_time, "period_start": r.period_start, "period_end": r.period_end,
                  "event_time": r.event_time, "available_at": r.available_at, "received_at": r.received_at,
                  "is_final": r.is_final, "ratio": r.ratio} for r in rows[-limit:]],
        "meaning": "descriptive statistics of the exchange's published ratio; a ratio above or below 1 is not "
                   "bullish or bearish, not a signal and not a forecast",
    }
