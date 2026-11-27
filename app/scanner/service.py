"""Scan orchestration: universe -> filters -> per-instrument analysis (Stage 5) -> conditions -> ranking.

Resource rules
--------------
* At most ``max_concurrency`` worker tasks; each runs one instrument at a time in a thread.
  Tasks are created once per scan (no per-instrument task explosion).
* Stored candles are analysed first. REST is used only to fill missing/stale series, at most
  ``max_fill_series`` per scan, through the existing (thread-safe, rate-limited, retrying)
  exchange adapter. A regional block / IP ban stops all further filling for the scan.
* No WebSocket subscriptions are opened by the scanner.
* One scan at a time per exchange: an in-process flag plus a PostgreSQL advisory lock
  (cross-process; in-process only on SQLite). Manual runs have a cooldown.
* Cancellation is cooperative (checked between instruments); each instrument and the whole scan
  have timeouts. A worker thread that times out finishes in the background but its result is dropped.
"""

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.database.models import ScannerRun
from app.market_data.errors import FATAL_FOR_RUN, ExchangeError
from app.market_data.exchange import ExchangeAdapter
from app.market_data.repository import CandleRepository
from app.market_data.service import MarketDataService
from app.market_data.stream.lock import SingleInstanceLock
from app.market_data.timeframes import Timeframe
from app.scanner.conditions import VOLATILITY_CHANGE_LOOKBACK, derive_conditions
from app.scanner.ranking import score_instrument
from app.scanner.universe import Instrument, UniverseService, UniverseSnapshot
from app.technical_analysis import indicators as ind
from app.technical_analysis.engine import DISCLAIMER, analyze_series
from app.technical_analysis.mtf import compare_timeframes
from app.technical_analysis.series import build_series

logger = logging.getLogger(__name__)

PARAM_FIELDS = (
    "timeframes", "primary_timeframe", "candles", "min_candles", "max_staleness_bars", "min_quote_volume_24h",
    "min_atr_percent", "max_atr_percent", "allowed_conditions", "include_symbols", "exclude_symbols",
    "max_symbols", "fill_missing", "max_fill_series", "fill_candles", "weights",
)


class ScanBusyError(Exception):
    """A scan for this exchange is already running (here or in another process)."""


class ScanCooldownError(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def scan_params(settings: Settings, **overrides: Any) -> dict[str, Any]:
    """Validated scan parameters: settings defaults + request overrides, validated by Settings itself."""
    unknown = set(overrides) - set(PARAM_FIELDS)
    if unknown:
        raise ValueError(f"unknown scan parameters: {sorted(unknown)}")
    data = settings.model_dump()
    data.update({f"scanner_{k}": v for k, v in overrides.items() if v is not None})
    checked = Settings(_env_file=None, **data)  # raises pydantic.ValidationError on bad values
    return {k: getattr(checked, f"scanner_{k}") for k in PARAM_FIELDS}


class _Budget:
    def __init__(self, limit: int) -> None:
        self._left, self._lock = limit, threading.Lock()
        self.used = 0
        self.blocked: str | None = None  # set when a fatal exchange error stops all filling

    def take(self) -> bool:
        with self._lock:
            if self.blocked or self._left <= 0:
                return False
            self._left -= 1
            self.used += 1
            return True


class _HttpCounter:
    """Counts HTTP requests sent by the adapter's httpx client (event hook)."""

    def __init__(self, adapter: Any) -> None:
        self.count = 0
        self._lock = threading.Lock()
        client = getattr(adapter, "_client", None)
        hooks = getattr(client, "event_hooks", None)
        self.available = hooks is not None
        if hooks is not None:
            existing = list(hooks.get("request", []))
            hooks["request"] = [*existing, self._hook]

    def _hook(self, request: Any) -> None:
        with self._lock:
            self.count += 1


class ScanRunRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def create(self, exchange: str, params: dict[str, Any], started_at: datetime) -> int:
        with self._sessions() as s:
            run = ScannerRun(exchange=exchange, status="running", started_at=started_at, params=params,
                             progress={"total": 0, "done": 0})
            s.add(run)
            s.commit()
            return run.id

    def update(self, run_id: int, **fields: Any) -> None:
        with self._sessions() as s:
            run = s.get(ScannerRun, run_id)
            for k, v in fields.items():
                setattr(run, k, v)
            s.commit()

    def get(self, run_id: int) -> ScannerRun | None:
        with self._sessions() as s:
            return s.get(ScannerRun, run_id)

    def latest(self, exchange: str, *, completed_only: bool = False) -> ScannerRun | None:
        stmt = select(ScannerRun).where(ScannerRun.exchange == exchange)
        if completed_only:
            stmt = stmt.where(ScannerRun.status.in_(("completed", "cancelled")))
        with self._sessions() as s:
            return s.scalars(stmt.order_by(ScannerRun.id.desc()).limit(1)).first()

    def prune(self, exchange: str, keep: int) -> int:
        with self._sessions() as s:
            ids = list(s.scalars(select(ScannerRun.id).where(ScannerRun.exchange == exchange)
                                 .order_by(ScannerRun.id.desc()).offset(keep)))
            if ids:
                s.execute(delete(ScannerRun).where(ScannerRun.id.in_(ids)))
                s.commit()
            return len(ids)


def _iso(t: Any) -> Any:
    return t.isoformat().replace("+00:00", "Z") if isinstance(t, datetime) else t


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return _iso(obj)


@dataclass(slots=True)
class ScanState:
    status: str = "idle"  # idle | running | cancelling
    run_id: int | None = None
    scan_uid: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    total: int = 0
    done: int = 0
    candidates: int = 0
    excluded: int = 0
    errors: int = 0
    last_error: str | None = None


class ScannerService:
    def __init__(self, *, settings: Settings, engine: Engine, adapter: ExchangeAdapter,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 universe: UniverseService | None = None) -> None:
        self._s = settings
        self._engine = engine
        self._adapter = adapter
        self._clock = clock
        self.exchange = adapter.name
        self.universe = universe or UniverseService(adapter, settings.scanner_universe_ttl_seconds, clock=clock)
        self._candles = CandleRepository(engine)
        self._market = MarketDataService(adapter, self._candles, page_size=settings.klines_page_size, clock=clock)
        self.runs = ScanRunRepository(engine)
        self._lock = SingleInstanceLock(engine, f"afa-scanner-{self.exchange}")
        self._busy = threading.Lock()
        self._cancel = threading.Event()
        self._last_manual_start = -1e18
        self._task: asyncio.Task | None = None
        self._http = _HttpCounter(adapter)
        self.state = ScanState()

    # ------------------------------------------------------------------ control

    def status(self) -> dict[str, Any]:
        st = self.state
        return {"exchange": self.exchange, "status": st.status, "run_id": st.run_id,
                "started_at": st.started_at, "finished_at": st.finished_at,
                "progress": {"total": st.total, "done": st.done, "candidates": st.candidates,
                             "excluded": st.excluded, "errors": st.errors},
                "last_error": st.last_error}

    def request_cancel(self) -> bool:
        if self.state.status != "running":
            return False
        self.state.status = "cancelling"
        self._cancel.set()
        return True

    async def start(self, params: dict[str, Any], *, manual: bool = True, refresh_universe: bool = False) -> int:
        """Begin a background scan and return its run id. Raises ScanBusyError / ScanCooldownError."""
        if manual:
            wait = self._s.scanner_min_run_interval_seconds - (time.monotonic() - self._last_manual_start)
            if wait > 0:
                raise ScanCooldownError(wait)
        if not self._busy.acquire(blocking=False):
            raise ScanBusyError("a scan is already running in this process")
        try:
            if not await asyncio.to_thread(self._lock.try_acquire):
                raise ScanBusyError("a scan is already running in another process")
        except BaseException:
            self._busy.release()
            raise
        if manual:
            self._last_manual_start = time.monotonic()
        started = self._clock()
        run_id = await asyncio.to_thread(self.runs.create, self.exchange, _jsonable(params), started)
        self._cancel.clear()
        self.state = ScanState(status="running", run_id=run_id, scan_uid=uuid.uuid4().hex, started_at=started)
        self._task = asyncio.create_task(self._run_guarded(run_id, params, refresh_universe), name=f"scan-{run_id}")
        return run_id

    async def run_to_completion(self, params: dict[str, Any], *, refresh_universe: bool = False) -> dict[str, Any]:
        """Start (no cooldown) and wait; returns the stored summary (CLI / tests)."""
        run_id = await self.start(params, manual=False, refresh_universe=refresh_universe)
        await self.wait()
        run = await asyncio.to_thread(self.runs.get, run_id)
        return {"run_id": run_id, "status": run.status, "summary": run.summary, "error": run.error}

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)

    # --------------------------------------------------------------------- scan

    async def _run_guarded(self, run_id: int, params: dict[str, Any], refresh_universe: bool) -> None:
        t0 = time.monotonic()
        http0 = self._http.count
        status, error, summary, results = "failed", None, None, None
        try:
            summary, results, cancelled = await asyncio.wait_for(
                self._scan(run_id, params, refresh_universe), timeout=self._s.scanner_scan_timeout_seconds)
            status = "cancelled" if cancelled else "completed"
        except asyncio.TimeoutError:
            error = f"scan timeout after {self._s.scanner_scan_timeout_seconds:g}s"
        except asyncio.CancelledError:
            status, error = "cancelled", "task cancelled"
            raise
        except ExchangeError as exc:
            error = f"exchange error: {exc.category.value}"
        except Exception as exc:  # noqa: BLE001 - recorded, never crashes the app
            logger.exception("Scan %s failed", run_id)
            error = f"unexpected error: {type(exc).__name__}"
        finally:
            finished = self._clock()
            if summary is not None:
                summary["duration_seconds"] = round(time.monotonic() - t0, 3)
                summary["http_requests"] = self._http.count - http0 if self._http.available else None
            try:
                await asyncio.to_thread(self.runs.update, run_id, status=status, finished_at=finished,
                                        summary=_jsonable(summary) if summary else None,
                                        results=_jsonable(results) if results is not None else None, error=error,
                                        progress=self._progress())
                await asyncio.to_thread(self.runs.prune, self.exchange, self._s.scanner_keep_runs)
            except Exception:  # noqa: BLE001
                logger.exception("Could not store scan run %s", run_id)
            self.state.status, self.state.finished_at, self.state.last_error = "idle", finished, error
            await asyncio.to_thread(self._lock.release)
            self._busy.release()
            logger.info("Scan %s %s in %.1fs", run_id, status, time.monotonic() - t0)

    def _progress(self) -> dict[str, Any]:
        st = self.state
        return {"total": st.total, "done": st.done, "candidates": st.candidates, "excluded": st.excluded,
                "errors": st.errors}

    async def _scan(self, run_id: int, p: dict[str, Any], refresh_universe: bool):
        universe: UniverseSnapshot = await asyncio.to_thread(self.universe.get, refresh=refresh_universe)
        selected, pre_excluded = self._select(universe, p)
        self.state.total = len(selected)
        now = self._clock()
        budget = _Budget(p["max_fill_series"] if p["fill_missing"] else 0)
        queue: asyncio.Queue[Instrument] = asyncio.Queue()
        for inst in selected:
            queue.put_nowait(inst)
        results: list[dict[str, Any]] = []
        lock = asyncio.Lock()

        async def worker() -> None:
            while not self._cancel.is_set():
                try:
                    inst = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    res = await asyncio.wait_for(asyncio.to_thread(self._analyse_instrument, inst, p, now, budget),
                                                 timeout=self._s.scanner_instrument_timeout_seconds)
                except asyncio.TimeoutError:
                    res = self._error_result(inst, now, f"instrument timeout after {self._s.scanner_instrument_timeout_seconds:g}s")
                except Exception as exc:  # noqa: BLE001 - one instrument never fails the scan
                    logger.exception("Scanner failed on %s", inst.symbol)
                    res = self._error_result(inst, now, f"analysis error: {type(exc).__name__}")
                async with lock:
                    results.append(res)
                    st = self.state
                    st.done += 1
                    st.candidates += res["status"] == "CANDIDATE"
                    st.excluded += res["status"] == "EXCLUDED"
                    st.errors += res["status"] == "ERROR"
                    if st.done % 10 == 0 or st.done == st.total:
                        await asyncio.to_thread(self.runs.update, run_id, progress=self._progress())

        n_workers = max(1, min(self._s.scanner_max_concurrency, len(selected)))
        await asyncio.gather(*(worker() for _ in range(n_workers)))
        cancelled = self._cancel.is_set()
        if cancelled:
            for inst in selected:
                if inst.symbol not in {r["instrument"] for r in results}:
                    results.append(self._excluded_result(inst, now, ["scan_cancelled_before_analysis"]))
        results.extend(pre_excluded)
        return self._summarise(universe, selected, results, p, budget, cancelled), self._order(results), cancelled

    # ---------------------------------------------------------------- selection

    def _select(self, universe: UniverseSnapshot, p: dict[str, Any]) -> tuple[list[Instrument], list[dict[str, Any]]]:
        now = self._clock()
        include, exclude = set(p["include_symbols"]), set(p["exclude_symbols"])
        kept, excluded = [], []
        for inst in universe.eligible:
            reasons = []
            if include and inst.symbol not in include:
                reasons.append("not_in_include_list")
            if inst.symbol in exclude:
                reasons.append("in_exclude_list")
            if p["min_quote_volume_24h"] > 0:
                if inst.quote_volume_24h is None:
                    reasons.append("liquidity_unknown")
                elif inst.quote_volume_24h < p["min_quote_volume_24h"]:
                    reasons.append(f"below_min_quote_volume_24h({inst.quote_volume_24h:.0f} < {p['min_quote_volume_24h']:g})")
            if reasons:
                if inst.symbol in include or not include:  # do not flood results with every non-included symbol
                    excluded.append(self._excluded_result(inst, now, reasons))
            else:
                kept.append(inst)
        kept.sort(key=lambda i: (-(i.quote_volume_24h or -1.0), i.symbol))  # most liquid first, deterministic
        for inst in kept[p["max_symbols"]:]:
            excluded.append({**self._excluded_result(inst, now, [f"over_max_symbols({p['max_symbols']})"]),
                             "status": "NOT_SELECTED"})  # eligible but outside this scan's limit: not analysed
        return kept[: p["max_symbols"]], excluded

    # ----------------------------------------------------------- per instrument

    def _maybe_fill(self, inst: Instrument, tf: Timeframe, p: dict[str, Any], now: datetime, budget: _Budget,
                    warnings: list[str]) -> list[Any]:
        rows = self._candles.get_candles(self.exchange, inst.symbol, tf, limit=p["candles"])
        closed = [r for r in rows if r.close_time <= now]
        age_bars = (now - closed[-1].close_time).total_seconds() / tf.seconds if closed else None
        need = len(closed) < p["min_candles"] or age_bars is None or age_bars > p["max_staleness_bars"]
        if need and p["fill_missing"]:
            if budget.take():
                try:
                    self._market.recover_recent(inst.symbol, tf, p["fill_candles"])
                    rows = self._candles.get_candles(self.exchange, inst.symbol, tf, limit=p["candles"])
                    warnings.append(f"FILLED_FROM_REST({tf.value})")
                except ExchangeError as exc:
                    warnings.append(f"FILL_FAILED({tf.value}: {exc.category.value})")
                    if exc.category in FATAL_FOR_RUN:
                        budget.blocked = exc.category.value
            else:
                warnings.append(f"FILL_SKIPPED({tf.value}: {'blocked: ' + budget.blocked if budget.blocked else 'budget exhausted'})")
        return rows

    def _analyse_instrument(self, inst: Instrument, p: dict[str, Any], now: datetime, budget: _Budget) -> dict[str, Any]:
        if self._cancel.is_set():
            return self._excluded_result(inst, now, ["scan_cancelled_before_analysis"])
        scan_warnings: list[str] = []
        per_tf: dict[str, dict[str, Any]] = {}
        vol_change: dict[str, float | None] = {}
        for name in p["timeframes"]:
            tf = Timeframe(name)
            rows = self._maybe_fill(inst, tf, p, now, budget, scan_warnings)
            series = build_series(rows, tf, now=now)
            per_tf[name] = analyze_series(series, now)
            vol_change[name] = _volatility_change(series)
        mtf = compare_timeframes(per_tf)
        primary_tf = p["primary_timeframe"]
        primary = per_tf[primary_tf]
        conditions = derive_conditions(primary, mtf, vol_change[primary_tf]) if "trend" in primary else []
        reasons = self._eligibility(primary, primary_tf, p, now, conditions)
        base = self._base_result(inst, now, per_tf, mtf, vol_change, scan_warnings, p)
        base["conditions"] = conditions
        if reasons:
            return {**base, "status": "EXCLUDED", "exclusion_reasons": reasons, "score": None, "ranking": None,
                    "explanations": [f"excluded: {r}" for r in reasons]}
        others = {tf: r for tf, r in per_tf.items() if tf != primary_tf}
        ranking = score_instrument(primary, mtf, conditions, p["weights"], others)
        explanations = [f"{c['condition']}: {c['evidence']}" for c in conditions] + [
            f"{k} = {v['value']:.2f} x weight {v['weight']:g} -> {v['points']:.1f} pts ({v['explanation']})"
            for k, v in ranking["components"].items()]
        if ranking["quality_penalties"]:
            explanations.append(f"quality factor {ranking['quality_factor']} from {ranking['quality_penalties']}")
        return {**base, "status": "CANDIDATE", "exclusion_reasons": [], "score": ranking["score"],
                "ranking": ranking, "explanations": explanations}

    def _eligibility(self, primary: dict[str, Any], tf_name: str, p: dict[str, Any], now: datetime,
                     conditions: list[dict[str, Any]]) -> list[str]:
        tf = Timeframe(tf_name)
        status = primary.get("status")
        if status == "NO_DATA":
            return [f"no_data({tf_name})"]
        if status == "ERROR":
            return [f"analysis_error({tf_name})"]
        reasons = []
        n = primary.get("candle_count", 0)
        if n < p["min_candles"]:
            reasons.append(f"insufficient_history({tf_name}: {n} < {p['min_candles']})")
        last_close = primary.get("last_close_time")
        if last_close is not None:
            age = (now - last_close).total_seconds() / tf.seconds
            if age > p["max_staleness_bars"]:
                reasons.append(f"stale_data({tf_name}: {age:.1f} bars > {p['max_staleness_bars']:g})")
        if status == "INSUFFICIENT_DATA" or (primary.get("trend") or {}).get("classification") in (None, "INSUFFICIENT_DATA"):
            reasons.append(f"insufficient_data_for_trend({tf_name})")
        if reasons:
            return reasons
        atr_pct = (primary.get("volatility") or {}).get("atr_percent_of_price")
        if p["min_atr_percent"] is not None or p["max_atr_percent"] is not None:
            if atr_pct is None:
                reasons.append("volatility_unknown")
            elif p["min_atr_percent"] is not None and atr_pct < p["min_atr_percent"]:
                reasons.append(f"volatility_below_min(ATR {atr_pct:.3f}% < {p['min_atr_percent']:g}%)")
            elif p["max_atr_percent"] is not None and atr_pct > p["max_atr_percent"]:
                reasons.append(f"volatility_above_max(ATR {atr_pct:.3f}% > {p['max_atr_percent']:g}%)")
        allowed = set(p["allowed_conditions"])
        if allowed and not allowed & {c["condition"] for c in conditions}:
            reasons.append(f"no_allowed_condition({sorted(allowed)})")
        return reasons

    # ------------------------------------------------------------------ results

    def _base_result(self, inst: Instrument, now: datetime, per_tf: dict[str, dict[str, Any]], mtf: dict[str, Any],
                     vol_change: dict[str, float | None], scan_warnings: list[str], p: dict[str, Any]) -> dict[str, Any]:
        compact = {}
        for tf, r in per_tf.items():
            trend, vol, volume, stc = r.get("trend") or {}, r.get("volatility") or {}, r.get("volume") or {}, r.get("structure") or {}
            compact[tf] = {
                "status": r.get("status"), "candle_count": r.get("candle_count"), "freshness": r.get("freshness"),
                "data_quality": r.get("data_quality"), "states": r.get("states"),
                "trend": {"classification": trend.get("classification"), "score": trend.get("score"),
                          "adx": (trend.get("strength") or {}).get("adx"), "category": (trend.get("strength") or {}).get("category")},
                "volatility": {"state": vol.get("state"), "atr_percent_of_price": vol.get("atr_percent_of_price"),
                               "atr_percentile": vol.get("atr_percentile"), "change_ratio_20": vol_change.get(tf)},
                "volume": {"state": volume.get("state"), "recent_5_to_previous_20_ratio": volume.get("recent_5_to_previous_20_ratio"),
                           "relative_volume_last_candle": volume.get("relative_volume_last_candle")},
                "structure": {"structure": stc.get("structure"), "consolidation": (stc.get("consolidation") or {}).get("detected"),
                              "events": [e["type"] for e in stc.get("events", [])],
                              "nearest_support": (stc.get("support_zones") or [None])[0],
                              "nearest_resistance": (stc.get("resistance_zones") or [None])[0]},
                "warnings": [w["code"] for w in r.get("warnings", [])],
            }
        return {
            "exchange": self.exchange, "instrument": inst.symbol, "scanned_at": now,
            "liquidity": {"quote_volume_24h_approx": inst.quote_volume_24h, "last_price": inst.last_price},
            "primary_timeframe": p["primary_timeframe"],
            "timeframes_analyzed": [tf for tf, r in per_tf.items() if r.get("status") in ("OK", "PARTIAL")],
            "data_freshness": {tf: (r.get("freshness") or {}).get("status", "NO_DATA") for tf, r in per_tf.items()},
            "timeframes": compact,
            "multi_timeframe": {k: mtf.get(k) for k in ("agreement", "trend_by_timeframe", "timeframes_excluded",
                                                        "excluded_reasons", "volatility_comparison")},
            "warnings": scan_warnings + [f"{tf}:{w}" for tf, r in compact.items() for w in r["warnings"]],
        }

    def _excluded_result(self, inst: Instrument, now: datetime, reasons: list[str]) -> dict[str, Any]:
        return {"exchange": self.exchange, "instrument": inst.symbol, "scanned_at": now, "status": "EXCLUDED",
                "liquidity": {"quote_volume_24h_approx": inst.quote_volume_24h, "last_price": inst.last_price},
                "exclusion_reasons": reasons, "score": None, "ranking": None, "conditions": [],
                "explanations": [f"excluded: {r}" for r in reasons], "warnings": []}

    def _error_result(self, inst: Instrument, now: datetime, error: str) -> dict[str, Any]:
        return {**self._excluded_result(inst, now, []), "status": "ERROR", "error": error,
                "explanations": [error]}

    @staticmethod
    def _order(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rank = {"CANDIDATE": 0, "EXCLUDED": 1, "ERROR": 2, "NOT_SELECTED": 3}
        out = sorted(results, key=lambda r: (rank[r["status"]], -(r["score"] or 0.0), r["instrument"]))
        n = 0
        for r in out:
            if r["status"] == "CANDIDATE":
                n += 1
                r["rank"] = n
            else:
                r["rank"] = None
        return out

    def _summarise(self, universe: UniverseSnapshot, selected: list[Instrument], results: list[dict[str, Any]],
                   p: dict[str, Any], budget: _Budget, cancelled: bool) -> dict[str, Any]:
        cands = sorted([r for r in results if r["status"] == "CANDIDATE"], key=lambda r: (-r["score"], r["instrument"]))
        counts: dict[str, int] = {}
        for r in cands:
            for c in r["conditions"]:
                counts[c["condition"]] = counts.get(c["condition"], 0) + 1
        fresh: dict[str, dict[str, int]] = {tf: {} for tf in p["timeframes"]}
        for r in results:
            for tf, f in (r.get("data_freshness") or {}).items():
                fresh[tf][f] = fresh[tf].get(f, 0) + 1
        reasons: dict[str, int] = {}
        for r in results:
            for reason in r.get("exclusion_reasons", []):
                key = reason.split("(")[0]
                reasons[key] = reasons.get(key, 0) + 1
        return {
            "exchange": self.exchange,
            "universe": universe.summary(),
            "instruments_discovered": universe.total_listed,
            "instruments_eligible": len(universe.eligible),
            "instruments_selected": len(selected),
            "instruments_analyzed": sum(1 for r in results if "timeframes" in r),
            "instruments_candidates": len(cands),
            "instruments_excluded": sum(1 for r in results if r["status"] == "EXCLUDED"),
            "instruments_not_selected": sum(1 for r in results if r["status"] == "NOT_SELECTED"),
            "instruments_with_errors": sum(1 for r in results if r["status"] == "ERROR"),
            "exclusion_reasons": reasons,
            "data_freshness": fresh,
            "conditions": counts,
            "rest_filled_series": budget.used,
            "rest_fill_blocked": budget.blocked,
            "cancelled": cancelled,
            "top_candidates": [{"rank": i + 1, "instrument": r["instrument"], "score": r["score"],
                                "conditions": [c["condition"] for c in r["conditions"]]} for i, r in enumerate(cands[:10])],
            "params": p,
            "disclaimer": SCANNER_DISCLAIMER,
        }


SCANNER_DISCLAIMER = (
    "Market discovery only. Scores rank how pronounced descriptive conditions are in stored data; they are "
    "not trading signals, not probabilities of profit and not prediction accuracy. " + DISCLAIMER
)


def _volatility_change(series: Any) -> float | None:
    """ATR(14) now / ATR(14) VOLATILITY_CHANGE_LOOKBACK candles ago, both converged (Stage 5 ATR function)."""
    if len(series) < 2:
        return None
    atr = ind.atr(series.high, series.low, series.close, 14)
    i_now, i_then = len(atr) - 1, len(atr) - 1 - VOLATILITY_CHANGE_LOOKBACK
    if i_then < ind.converged_candles("atr_14") - 1 or atr[i_then] in (None, 0) or atr[i_now] is None:
        return None
    return atr[i_now] / atr[i_then]


def create_scanner_service(settings: Settings, engine: Engine) -> ScannerService:
    from app.market_data.api import get_adapter_for  # shared adapter = shared rate limiter with /market

    return ScannerService(settings=settings, engine=engine, adapter=get_adapter_for(settings.scanner_exchange))
