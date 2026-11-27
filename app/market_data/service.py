"""Historical download + persistence service."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.market_data.errors import FATAL_FOR_RUN, ExchangeError, FailureCategory
from app.market_data.exchange import ExchangeAdapter
from app.market_data.gaps import find_missing_ranges
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.market_data.universe import UniverseResult, select_universe

logger = logging.getLogger(__name__)

MAX_PAGES_PER_RANGE = 10_000  # safety net against pagination bugs


@dataclass(slots=True)
class SeriesSyncReport:
    symbol: str
    timeframe: str
    requests: int = 0
    fetched: int = 0
    inserted: int = 0
    updated: int = 0
    skipped_duplicates: int = 0
    skipped_provisional: int = 0
    ranges_attempted: int = 0
    remaining_gaps: int = 0  # missing candles still absent after the run
    error_category: str | None = None

    @property
    def ok(self) -> bool:
        return self.error_category is None


@dataclass(slots=True)
class SyncReport:
    exchange: str
    selected: list[str] = field(default_factory=list)
    unavailable: dict[str, str] = field(default_factory=dict)
    series: list[SeriesSyncReport] = field(default_factory=list)
    aborted_reason: str | None = None  # set when the whole run was stopped early

    @property
    def ok(self) -> bool:
        return self.aborted_reason is None and all(s.ok for s in self.series)


ProgressCallback = Callable[[int, int, SeriesSyncReport], None]


class MarketDataService:
    def __init__(
        self,
        adapter: ExchangeAdapter,
        repository: CandleRepository,
        *,
        page_size: int = 1000,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._adapter = adapter
        self._repo = repository
        self._page_size = page_size
        self._clock = clock

    def resolve_universe(self, requested: list[str]) -> UniverseResult:
        return select_universe(self._adapter.list_contracts(), requested)

    # --------------------------------------------------------- one series

    def sync_series(
        self,
        symbol: str,
        timeframe: Timeframe,
        lookback_days: int,
        *,
        include_provisional: bool = False,
        lookback: timedelta | None = None,
    ) -> SeriesSyncReport:
        """Bring one (symbol, timeframe) up to date within the lookback window.

        Fetches the head (older than what is stored), interior gaps and the tail
        (newer than what is stored). Raises ``ExchangeError`` on exchange failure.
        """
        report = SeriesSyncReport(symbol=symbol, timeframe=timeframe.value)
        name = self._adapter.name
        now = self._clock()
        current_open = timeframe.floor(now)
        window_end = current_open if include_provisional else current_open - timeframe.delta
        window_start = timeframe.floor(now - (lookback or timedelta(days=lookback_days)))
        if window_end < window_start:
            return report

        stored = self._repo.list_open_times(name, symbol, timeframe, window_start, window_end)
        ranges: list[tuple[datetime, datetime]] = []
        if not stored:
            ranges.append((window_start, window_end))
        else:
            first, last = stored[0], stored[-1]
            if first > window_start:
                ranges.append((window_start, first - timeframe.delta))
            ranges.extend((g.start, g.end) for g in find_missing_ranges(stored, timeframe, first, last))
            if last < window_end:
                ranges.append((last + timeframe.delta, window_end))

        for start, end in ranges:
            report.ranges_attempted += 1
            self._download_range(symbol, timeframe, start, end, report, include_provisional)

        after = self._repo.list_open_times(name, symbol, timeframe, window_start, window_end)
        if after:
            report.remaining_gaps = sum(
                g.missing_count for g in find_missing_ranges(after, timeframe, after[0], after[-1])
            )
        return report

    def _download_range(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        report: SeriesSyncReport,
        include_provisional: bool,
    ) -> None:
        backward = self._adapter.pagination == "backward"
        cursor = end if backward else start
        for _ in range(MAX_PAGES_PER_RANGE):
            if (cursor < start) if backward else (cursor > end):
                return
            candles = self._adapter.fetch_candles(
                symbol,
                timeframe,
                start_time=start if backward else cursor,
                end_time=cursor if backward else end,
                limit=self._page_size,
            )
            report.requests += 1
            report.fetched += len(candles)
            if not candles:
                return  # the exchange has nothing (e.g. before listing); not an error
            saved = self._repo.save_candles(candles, include_provisional=include_provisional)
            report.inserted += saved.inserted
            report.updated += saved.updated
            report.skipped_duplicates += saved.skipped_duplicates
            report.skipped_provisional += saved.skipped_provisional
            if backward:
                next_cursor = candles[0].open_time - timeframe.delta
                progressed = next_cursor < cursor
            else:
                next_cursor = candles[-1].open_time + timeframe.delta
                progressed = next_cursor > cursor
            if not progressed:
                raise ExchangeError(
                    FailureCategory.MALFORMED_RESPONSE,
                    f"pagination did not advance for {symbol} {timeframe}",
                )
            cursor = next_cursor
            if len(candles) < self._page_size:
                return

    def recover_recent(self, symbol: str, timeframe: Timeframe, max_candles: int) -> SeriesSyncReport:
        """Fill missing closed candles inside the most recent ``max_candles`` bars (REST).

        Used by the live stream after a disconnect or a detected gap. Idempotent: stored
        candles are never re-downloaded or duplicated.
        """
        return self.sync_series(
            symbol, timeframe, 1, lookback=timeframe.delta * max_candles
        )

    # ------------------------------------------------------- many series

    def sync_all(
        self,
        symbols: list[str],
        timeframes: list[Timeframe],
        lookback_days: dict[str, int],
        *,
        include_provisional: bool = False,
        progress: ProgressCallback | None = None,
    ) -> SyncReport:
        """Sync every selected symbol x timeframe, isolating per-series failures.

        Unavailable symbols are reported, not synced. A regional restriction or
        IP ban aborts the whole run (every further request would fail the same way).
        """
        report = SyncReport(exchange=self._adapter.name)
        try:
            universe = self.resolve_universe(symbols)
        except ExchangeError as exc:
            report.aborted_reason = exc.category.value
            return report
        report.selected = universe.selected
        report.unavailable = universe.unavailable

        total = len(universe.selected) * len(timeframes)
        done = 0
        for symbol in universe.selected:
            for timeframe in timeframes:
                try:
                    series = self.sync_series(
                        symbol,
                        timeframe,
                        lookback_days[timeframe.value],
                        include_provisional=include_provisional,
                    )
                except ExchangeError as exc:
                    series = SeriesSyncReport(symbol, timeframe.value, error_category=exc.category.value)
                    logger.error("Sync failed for %s %s: %s", symbol, timeframe.value, exc.category.value)
                    if exc.category in FATAL_FOR_RUN:
                        report.series.append(series)
                        report.aborted_reason = exc.category.value
                        return report
                report.series.append(series)
                done += 1
                if progress is not None:
                    progress(done, total, series)
        return report

