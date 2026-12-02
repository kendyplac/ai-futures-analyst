"""Planned historical collection (Stage 13.5) on top of the EXISTING collectors - nothing is re-implemented:

* candles: ``MarketDataService.sync_series`` (head, interior gaps and tail of the window only; idempotent upsert;
  a stored final candle is never modified);
* open interest: ``OpenInterestCollector.backfill`` (paginated, newest first, at most 100 bars per request);
* funding: ``FundingCollector.backfill`` (settled history);
* long/short: ``LongShortCollector.backfill`` (dataset ``accounts``).

Those already page, respect the shared rate limiter, retry transient failures with backoff, enforce request budgets
and save idempotently. This module adds what a long collection needs: a validated PLAN with hard caps (no unlimited
collection), a DRY RUN that estimates the work from what is already stored (no network), per-item PROGRESS stored in
``collection_runs`` (so an interrupted run is RESUMED item by item - finished items are not fetched again), the
source metadata of every item, and a GAP REPORT of each series after it was collected.
"""

import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

DATASETS = ("candles", "open_interest", "funding", "long_short")
CANDLE_SERIES = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
OI_SERIES = {"5m": 300, "15m": 900, "1H": 3600, "4H": 14400, "1Dutc": 86400}
LS_SERIES = {"5m": 300, "1H": 3600, "1D": 86400}
# hard caps per item (days back from now): no single operation collects unlimited history
MAX_DAYS = {("candles", "5m"): 90, ("candles", "15m"): 365, ("candles", "1h"): 730, ("candles", "4h"): 1500,
            ("candles", "1d"): 3000, ("open_interest", None): 366, ("funding", None): 366, ("long_short", None): 366}
PAGE_ROWS = 100  # the most conservative page size of the endpoints used (requests are estimated with it)
DEFAULT_LIMITS = {"max_items": 40, "max_estimated_requests": 3000}
# what OKX serves (verified 2026-12-01): about 1,440 bars of open interest / long-short per period, 90 days of 4H open
# interest and of settled funding - asking for more returns nothing older, it is not an error
SOURCE_NOTES = {"candles": "OKX /api/v5/market/history-candles via MarketDataService.sync_series",
                "open_interest": "OKX /api/v5/rubik/stat/contracts/open-interest-history via OpenInterestCollector",
                "funding": "OKX /api/v5/public/funding-rate-history via FundingCollector",
                "long_short": "OKX /api/v5/rubik/stat/... long-short ratio (accounts) via LongShortCollector"}


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    dataset: str
    symbol: str
    series: str | None  # candle timeframe / OI or long-short period; None for funding
    days: int

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        return now - timedelta(days=self.days), now


def build_plan(*, symbols: list[str], candles: dict[str, int] | None = None,
               open_interest: dict[str, int] | None = None, funding_days: int | None = None,
               long_short: dict[str, int] | None = None, limits: dict[str, int] | None = None) -> tuple[list[Item],
                                                                                                      dict[str, int]]:
    limits = {**DEFAULT_LIMITS, **(limits or {})}
    if not symbols:
        raise PlanError("give at least one symbol")
    items: list[Item] = []
    for symbol in symbols:
        for tf, days in (candles or {}).items():
            if tf not in CANDLE_SERIES:
                raise PlanError(f"candle timeframe {tf!r}: allowed {list(CANDLE_SERIES)}")
            items.append(Item("candles", symbol, tf, days))
        for period, days in (open_interest or {}).items():
            if period not in OI_SERIES:
                raise PlanError(f"open-interest period {period!r}: allowed {list(OI_SERIES)}")
            items.append(Item("open_interest", symbol, period, days))
        if funding_days:
            items.append(Item("funding", symbol, None, funding_days))
        for period, days in (long_short or {}).items():
            if period not in LS_SERIES:
                raise PlanError(f"long/short period {period!r}: allowed {list(LS_SERIES)} (OKX has no 4H long/short)")
            items.append(Item("long_short", symbol, period, days))
    if not items:
        raise PlanError("the plan is empty: choose candles, open interest, funding or long/short")
    for it in items:
        cap = MAX_DAYS.get((it.dataset, it.series)) or MAX_DAYS[(it.dataset, None)]
        if not 1 <= it.days <= cap:
            raise PlanError(f"{it.dataset} {it.series or ''} {it.symbol}: days must be 1..{cap} per operation")
    if len(items) > limits["max_items"]:
        raise PlanError(f"{len(items)} items > max_items {limits['max_items']}: split the collection")
    return items, limits


def _stored(engine: Engine, item: Item, now: datetime, exchange: str) -> dict[str, Any]:
    """What is already stored inside the item's window (no network)."""
    from app.database import models as m
    from app.market_data.repository import CandleRepository
    from app.market_data.timeframes import Timeframe

    start, end = item.window(now)
    if item.dataset == "candles":
        tf = Timeframe(item.series)
        times = CandleRepository(engine).list_open_times(exchange, item.symbol, tf, tf.floor(start), tf.floor(end))
        step = tf.delta
    else:
        with Session(engine) as session:
            if item.dataset == "funding":
                model, col, filt, step = m.DerivativeFundingRate, m.DerivativeFundingRate.funding_time, \
                    [m.DerivativeFundingRate.kind == "settled"], timedelta(hours=8)
            else:  # exactly the series this collector writes (other sources at the same period are not counted)
                from app.derivatives.long_short import series_source
                from app.derivatives.open_interest import history_source

                oi = item.dataset == "open_interest"
                model = m.DerivativeOpenInterest if oi else m.DerivativeLongShortRatio
                seconds = (OI_SERIES if oi else LS_SERIES)[item.series]
                col, step = model.period_end, timedelta(seconds=seconds)
                source = history_source(item.series) if oi else series_source("accounts", item.series)
                filt = [model.period_seconds == seconds, model.source == source]
            scope = [item.symbol, item.symbol.split("-")[0]] if item.dataset == "long_short" else [item.symbol]
            times = list(session.scalars(select(col).where(model.exchange == exchange, model.symbol.in_(scope),
                                                           col >= start, col <= end, *filt).order_by(col)))
    expected = int((end - start) / step)
    missing = max(0, expected - len(set(times)))
    return {"stored": len(times), "expected_in_window": expected, "missing_in_window": missing,
            "first": times[0] if times else None, "last": times[-1] if times else None,
            "estimated_requests": math.ceil(missing / PAGE_ROWS) if missing else 0}


def stored_state(engine: Engine, item: Item, now: datetime, exchange: str = "okx") -> dict[str, Any]:
    """What is stored of the item's series inside its window (``first`` / ``last`` time, counts; no network). Used by
    the forward-test tick to reach back to the newest stored row after an outage (Stage 14.1)."""
    return _stored(engine, item, now, exchange)


def dry_run(engine: Engine, items: list[Item], limits: dict[str, int], *, now: datetime,
            exchange: str = "okx") -> dict[str, Any]:
    rows = [{**asdict(it), **_stored(engine, it, now, exchange)} for it in items]
    total = sum(r["estimated_requests"] for r in rows)
    return {"dry_run": True, "now": now, "items": rows, "estimated_requests": total,
            "within_limits": total <= limits["max_estimated_requests"], "limits": limits,
            "notes": [("Nothing was fetched. Estimates count missing rows in each window at 100 rows per request; "
                       "the exchange may serve less history than asked (that is reported, never filled).")]}


class SharedContracts:
    """An adapter whose ``list_contracts`` is fetched ONCE per collection run and shared by its derivative items
    (Stage 14.1: with 15 instruments each tick would otherwise download the full OKX instrument list ~90 times).
    Everything else is delegated unchanged; eligibility is still checked against the live list on every run."""

    def __init__(self, adapter: Any, cache: dict[str, Any]) -> None:
        self._adapter, self._cache = adapter, cache

    def list_contracts(self) -> Any:
        if "contracts" not in self._cache:
            self._cache["contracts"] = self._adapter.list_contracts()
        return self._cache["contracts"]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._adapter, name)


def default_executors(engine: Engine, settings: Any) -> dict[str, Callable[[Item, datetime], dict[str, Any]]]:
    """The existing collectors, one per dataset (each call is one item). The live instrument list is fetched once per
    set of executors (one collection run), not once per item."""
    from app.derivatives.funding import FundingCollector
    from app.derivatives.long_short import LongShortCollector
    from app.derivatives.open_interest import OpenInterestCollector
    from app.derivatives.repository import DerivativesRepository
    from app.market_data.exchange import create_adapter
    from app.market_data.repository import CandleRepository
    from app.market_data.service import MarketDataService
    from app.market_data.timeframes import Timeframe

    def candles(item: Item, now: datetime) -> dict[str, Any]:
        adapter = create_adapter(settings, "okx")
        try:
            r = MarketDataService(adapter, CandleRepository(engine)).sync_series(
                item.symbol, Timeframe(item.series), item.days)
            return {"inserted": r.inserted, "requests": r.requests, "remaining_gaps": r.remaining_gaps,
                    "error": r.error_category}
        finally:
            getattr(adapter, "close", lambda: None)()

    shared: dict[str, Any] = {}

    def derivatives(item: Item, now: datetime) -> dict[str, Any]:
        adapter = SharedContracts(create_adapter(settings, settings.derivatives_exchange), shared)
        repo = DerivativesRepository(engine)
        start, end = item.window(now)
        try:
            if item.dataset == "open_interest":
                reports = OpenInterestCollector(settings, repo, adapter).backfill([item.symbol], item.series,
                                                                                  start, end)
            elif item.dataset == "funding":
                reports = FundingCollector(settings, repo, adapter).backfill([item.symbol], start, end)
            else:
                reports = LongShortCollector(settings, repo, adapter).backfill([item.symbol], ["accounts"],
                                                                               item.series, start, end, [])
            reports = reports if isinstance(reports, list) else [reports]  # long/short returns ONE run report
            data = [asdict(r) if hasattr(r, "__dataclass_fields__") else dict(r) for r in reports]
            inserted = sum(_inserted(d) for d in data)
            errors = [d.get("error") or d.get("stopped") for d in data if d.get("error") or d.get("stopped")]
            return {"inserted": inserted, "error": "; ".join(str(e) for e in errors)[:500] or None}
        finally:
            getattr(adapter, "close", lambda: None)()

    return {"candles": candles, "open_interest": derivatives, "funding": derivatives, "long_short": derivatives}


def _inserted(report: Any) -> int:
    if isinstance(report, dict):
        return int(report.get("inserted", 0)) if "inserted" in report and isinstance(report["inserted"], int) else \
            sum(_inserted(v) for v in report.values() if isinstance(v, (dict, list)))
    if isinstance(report, list):
        return sum(_inserted(v) for v in report)
    return 0


def _gap_report(engine: Engine, item: Item, now: datetime, exchange: str) -> dict[str, Any]:
    s = _stored(engine, item, now, exchange)
    return {k: s[k] for k in ("stored", "expected_in_window", "missing_in_window", "first", "last")}


class CollectionRepository:
    """``collection_runs``: progress is updated only while a run is running; a completed run is final."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def create(self, *, now: datetime, exchange: str, items: list[Item], limits: dict[str, int],
               source: dict[str, Any]) -> int:
        from app.database.models import CollectionRun

        with Session(self.engine) as session, session.begin():
            run = CollectionRun(created_at=now, updated_at=now, status="running", exchange=exchange,
                                plan=[asdict(i) for i in items], limits=limits, source=source,
                                progress=[{"status": "pending"} for _ in items])
            session.add(run)
            session.flush()
            return run.id

    def get(self, run_id: int) -> Any:
        from app.database.models import CollectionRun

        with Session(self.engine) as session:
            return session.get(CollectionRun, run_id)

    def runs(self, limit: int = 50) -> list[Any]:
        from app.database.models import CollectionRun

        with Session(self.engine) as session:
            return list(session.scalars(select(CollectionRun).order_by(CollectionRun.created_at.desc(),
                                                                       CollectionRun.id.desc()).limit(limit)))

    def save_progress(self, run_id: int, progress: list[dict[str, Any]], *, now: datetime,
                      status: str = "running", finished: bool = False) -> None:
        from app.database.models import CollectionRun
        from app.derivatives.api import exact_json

        with Session(self.engine) as session, session.begin():
            done = session.execute(update(CollectionRun).where(CollectionRun.id == run_id,
                                                               CollectionRun.status == "running")
                                   .values(progress=exact_json(progress), updated_at=now, status=status,
                                           finished_at=now if finished else None))
            if done.rowcount != 1:
                raise RuntimeError(f"collection run {run_id} is not running: a finished run is never modified")

    def reopen(self, run_id: int, *, now: datetime) -> None:
        """An interrupted, failed or partial run continues (resume); a completed one cannot."""
        from app.database.models import CollectionRun

        with Session(self.engine) as session, session.begin():
            done = session.execute(update(CollectionRun).where(
                CollectionRun.id == run_id, CollectionRun.status.in_(["interrupted", "failed", "partial"]))
                .values(status="running", updated_at=now, finished_at=None))
            if done.rowcount != 1:
                raise RuntimeError(f"collection run {run_id} cannot be resumed (completed, running or unknown)")


def execute(engine: Engine, run_id: int, *, executors: dict[str, Callable[[Item, datetime], dict[str, Any]]],
            clock: Callable[[], datetime] = lambda: datetime.now(UTC), exchange: str = "okx",
            progress_cb: Callable[[int, int, dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Run every item not yet done, saving progress after each one. Ctrl+C -> ``interrupted`` (resumable)."""
    repo = CollectionRepository(engine)
    run = repo.get(run_id)
    items = [Item(**p) for p in run.plan]
    progress = [dict(p) for p in run.progress]
    try:
        for n, (item, state) in enumerate(zip(items, progress, strict=True), start=1):
            if state.get("status") == "done":
                continue
            started = clock()
            try:
                out = executors[item.dataset](item, started)
                state.update({"status": "failed" if out.get("error") else "done", "started_at": started,
                              "finished_at": clock(), "inserted": out.get("inserted", 0), "error": out.get("error"),
                              "source": SOURCE_NOTES[item.dataset],
                              "gaps_after": _gap_report(engine, item, clock(), exchange)})
            except KeyboardInterrupt:
                state.update({"status": "pending", "note": "interrupted before completion; resumable"})
                raise
            except Exception as exc:  # noqa: BLE001 - one failing item never discards the others
                state.update({"status": "failed", "started_at": started, "finished_at": clock(),
                              "error": f"{type(exc).__name__}: {exc}"[:500], "source": SOURCE_NOTES[item.dataset]})
            repo.save_progress(run_id, progress, now=clock())
            if progress_cb:
                progress_cb(n, len(items), state)
    except KeyboardInterrupt:
        repo.save_progress(run_id, progress, now=clock(), status="interrupted", finished=True)
        raise
    failed = sum(1 for p in progress if p["status"] == "failed")
    status = "completed" if not failed else ("failed" if failed == len(progress) else "partial")
    repo.save_progress(run_id, progress, now=clock(), status=status, finished=True)
    return run_view(repo.get(run_id))


def run_view(run: Any) -> dict[str, Any]:
    items = [{**plan, **prog} for plan, prog in zip(run.plan, run.progress, strict=True)]
    return {"id": run.id, "status": run.status, "created_at": run.created_at, "updated_at": run.updated_at,
            "finished_at": run.finished_at, "exchange": run.exchange, "limits": run.limits, "source": run.source,
            "items": items, "done": sum(1 for i in items if i["status"] == "done"),
            "failed": sum(1 for i in items if i["status"] == "failed"),
            "pending": sum(1 for i in items if i["status"] == "pending"),
            "resumable": run.status in ("interrupted", "failed", "partial")}
