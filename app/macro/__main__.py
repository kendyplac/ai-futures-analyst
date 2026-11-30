"""Macro calendar CLI (Stage 9). One-shot commands; ``run`` loops in the foreground until its duration or Ctrl+C.

    python -m app.macro fetch [--sources fed_calendar,fed_rate_decisions]
    python -m app.macro run --interval 3600 [--duration SECONDS] [--sources A,B]   # foreground, single instance
    python -m app.macro events [--start ISO] [--end ISO] [--category c,d] [--country US] [--importance high,critical]
                               [--status upcoming,released] [--rows 100] [--offset 0] [--as-of ISO]
    python -m app.macro event ID [--as-of ISO]
    python -m app.macro upcoming [--hours 168] [--min-importance medium] [--category c] [--country US]
                                 [--rows 100] [--offset 0] [--as-of ISO]
    python -m app.macro risk [--as-of ISO]
    python -m app.macro summary [--days 7] [--as-of ISO]
    python -m app.macro sources
    python -m app.macro analyze

``fetch`` and ``run`` call the verified public sources (no keys) and need AFA_MACRO_ENABLED=true; all other
commands only read the database and print the same JSON as the matching ``GET /macro/...`` route.
Exit codes: 0 ok; 1 a source failed (fetch / run) or the single-instance lock is held; 2 invalid arguments, an
unknown event or no database; 3 collection disabled.
"""

import argparse
import json
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.config import get_settings
from app.core.logging import configure_logging
from app.derivatives.api import exact_json
from app.macro.analysis import CATEGORIES, IMPORTANCE
from app.macro.collector import (
    MacroCollectionDisabled,
    MacroCollector,
    build_fetcher,
    reanalyze,
)
from app.macro.repository import MacroRepository, QueryTooLarge
from app.macro.risk import IMPORTANCE_ORDER, STATUSES
from app.macro.sources import SOURCES
from app.macro.views import (
    COUNTRIES,
    EventQuery,
    ParamError,
    check_page,
    event_view,
    event_window,
    events_view,
    parse_importance,
    parse_list,
    risk_view,
    sources_view,
    summary_view,
    upcoming_view,
)

LOCK_NAME = "afa-macro-collector"


def _iso(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {text!r}") from None
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamps need a timezone, e.g. 2026-11-01T00:00:00Z")
    return value.astimezone(UTC)


def _dump(obj: Any) -> str:
    return json.dumps(exact_json(obj), indent=2)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.macro")
    sub = ap.add_subparsers(dest="cmd", required=True)
    fetch = sub.add_parser("fetch", help="collect the verified sources once (needs AFA_MACRO_ENABLED=true)")
    fetch.add_argument("--sources", help=f"comma-separated subset of AFA_MACRO_SOURCES; known: {','.join(SOURCES)}")
    run = sub.add_parser("run", help="collect repeatedly in the foreground (single instance, Ctrl+C stops)")
    run.add_argument("--interval", type=int, default=3600, help="seconds between runs (60..86400)")
    run.add_argument("--duration", type=float, help="stop after this many seconds (default: until stopped)")
    run.add_argument("--sources")
    ev = sub.add_parser("events", help="events scheduled in a window as known at as_of, as GET /macro/events")
    ev.add_argument("--start", type=_iso)
    ev.add_argument("--end", type=_iso)
    ev.add_argument("--category", help=f"comma-separated: {','.join(CATEGORIES)}")
    ev.add_argument("--country", help=f"comma-separated: {','.join(COUNTRIES)}")
    ev.add_argument("--importance", help=f"comma-separated: {','.join(IMPORTANCE)}")
    ev.add_argument("--status", help=f"comma-separated: {','.join(STATUSES)}")
    ev.add_argument("--rows", type=int, default=100)
    ev.add_argument("--offset", type=int, default=0)
    ev.add_argument("--as-of", type=_iso)
    one = sub.add_parser("event", help="one event with its revisions, as GET /macro/events/{event_id}")
    one.add_argument("event_id", type=int)
    one.add_argument("--as-of", type=_iso)
    up = sub.add_parser("upcoming", help="events still ahead, as GET /macro/upcoming")
    up.add_argument("--hours", type=int, default=168)
    up.add_argument("--min-importance", default="medium", choices=list(IMPORTANCE_ORDER))
    up.add_argument("--category")
    up.add_argument("--country")
    up.add_argument("--rows", type=int, default=100)
    up.add_argument("--offset", type=int, default=0)
    up.add_argument("--as-of", type=_iso)
    risk = sub.add_parser("risk", help="event risk at as_of, as GET /macro/risk")
    risk.add_argument("--as-of", type=_iso)
    summ = sub.add_parser("summary", help="calendar summary, as GET /macro/summary")
    summ.add_argument("--days", type=int, default=7)
    summ.add_argument("--as-of", type=_iso)
    sub.add_parser("sources", help="the sources and their collection state, as GET /macro/sources")
    sub.add_parser("analyze", help="classify stored events that lack an analysis under the current rules")
    return ap


def main(argv: list[str] | None = None, *, engine: Any = None, fetcher_factory: Callable[[Any], Any] | None = None,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    repo = MacroRepository(engine)
    now = clock()
    try:
        if args.cmd in ("fetch", "run"):
            return _collect(args, settings, repo, engine, fetcher_factory, sleep, clock)
        if args.cmd == "sources":
            print(_dump(sources_view(repo, settings, now=now)))
            return 0
        if args.cmd == "analyze":
            print(_dump(reanalyze(repo, at=now)))
            return 0
        as_of = args.as_of or now
        if as_of > now:
            raise ParamError("invalid_as_of", "--as-of cannot be in the future")
        if args.cmd == "events":
            check_page(args.rows, args.offset)
            start, end = event_window(as_of, args.start, args.end)
            q = EventQuery(as_of=as_of, start=start, end=end, categories=parse_list(args.category, CATEGORIES, "category"),
                           countries=parse_list(args.country, COUNTRIES, "country"),
                           importance=parse_list(args.importance, IMPORTANCE, "importance"),
                           statuses=parse_list(args.status, STATUSES, "status"), limit=args.rows, offset=args.offset)
            print(_dump(events_view(repo, settings, q)))
            return 0
        if args.cmd == "event":
            view = event_view(repo, settings, args.event_id, as_of) if args.event_id >= 1 else None
            if view is None:
                print("no such macro event known at as_of", file=sys.stderr)
                return 2
            print(_dump(view))
            return 0
        if args.cmd == "upcoming":
            check_page(args.rows, args.offset)
            print(_dump(upcoming_view(repo, settings, as_of=as_of, hours=args.hours,
                                      min_importance=parse_importance(args.min_importance),
                                      categories=parse_list(args.category, CATEGORIES, "category"),
                                      countries=parse_list(args.country, COUNTRIES, "country"), limit=args.rows,
                                      offset=args.offset)))
            return 0
        if args.cmd == "risk":
            print(_dump(risk_view(repo, settings, as_of=as_of)))
            return 0
        print(_dump(summary_view(repo, settings, as_of=as_of, days=args.days)))
        return 0
    except (ParamError, QueryTooLarge) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


def _sources_arg(text: str | None) -> list[str] | None:
    return [s.strip() for s in text.split(",") if s.strip()] if text else None


def _collect(args: argparse.Namespace, settings: Any, repo: MacroRepository, engine: Any,
             fetcher_factory: Callable[[Any], Any] | None, sleep: Callable[[float], None],
             clock: Callable[[], datetime]) -> int:
    from app.market_data.stream.lock import SingleInstanceLock

    if not settings.macro_enabled:
        print("macro collection is disabled (AFA_MACRO_ENABLED=false). Set AFA_MACRO_ENABLED=true to collect "
              "(verified public sources only, no keys).", file=sys.stderr)
        return 3
    if args.cmd == "run" and (not 60 <= args.interval <= 86400 or (args.duration is not None and args.duration <= 0)):
        print("--interval must be 60..86400 and --duration > 0", file=sys.stderr)
        return 2
    lock = SingleInstanceLock(engine, LOCK_NAME)
    if not lock.try_acquire():
        print("another macro collector is running (single-instance lock held)", file=sys.stderr)
        return 1
    fetcher = (fetcher_factory or build_fetcher)(settings)
    stop: list[str] = []
    previous = {}
    if args.cmd == "run":
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[sig] = signal.signal(sig, lambda signum, _frame: stop.append(signal.Signals(signum).name))
            except ValueError:  # not the main thread (tests)
                pass
    try:
        collector = MacroCollector(settings, repo, fetcher=fetcher, clock=clock)
        sources = _sources_arg(args.sources)
        if args.cmd == "fetch":
            report = collector.collect(sources)
            print(_dump(report))
            return 1 if any(r["status"] == "failed" for r in report["sources"]) else 0
        started, runs, failed_runs, last = clock(), 0, 0, None
        while not stop:
            last = collector.collect(sources)
            runs += 1
            failed_runs += any(r["status"] == "failed" for r in last["sources"])
            waited = 0.0
            while not stop and waited < args.interval:
                if args.duration is not None and (clock() - started).total_seconds() >= args.duration:
                    stop.append("duration_elapsed")
                    break
                sleep(min(1.0, args.interval - waited))
                waited += 1.0
        print(_dump({"runs": runs, "runs_with_failed_sources": failed_runs, "stop_reason": stop[0],
                     "last_report": last}))
        return 1 if failed_runs else 0
    except MacroCollectionDisabled as exc:  # pragma: no cover - checked above
        print(str(exc), file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        lock.release()
        close = getattr(fetcher, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    raise SystemExit(main())
