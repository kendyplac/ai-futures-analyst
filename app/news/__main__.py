"""News CLI (Stage 8). One-shot commands; ``run`` loops in the foreground until its duration or Ctrl+C.

    python -m app.news fetch [--sources okx_announcements,fed_press_all]
    python -m app.news run --interval 600 [--duration SECONDS] [--sources A,B]   # foreground, single instance
    python -m app.news sources
    python -m app.news list [--symbol BTC] [--hours 24 | --start ISO] [--category c,d] [--direction d] [--source s]
                            [--min-relevance N] [--min-impact N] [--min-confidence N] [--sort newest|attention]
                            [--rows 20] [--offset 0] [--as-of ISO] [--direct-only]
    python -m app.news summary [--symbol BTC-USDT-SWAP] [--hours 24] [--as-of ISO]
    python -m app.news analyze [--since ISO]

``fetch`` and ``run`` call the approved public sources (no keys) and need AFA_NEWS_ENABLED=true; all other
commands only read the database. ``list`` prints the JSON of ``GET /news/items``; ``summary`` the JSON of
``GET /news/summary`` or, with ``--symbol``, of ``GET /news/instrument/okx/{symbol}/summary``.
Exit codes: 0 ok; 1 a source failed (fetch / run) or the single-instance lock is held; 2 invalid arguments or
no database; 3 collection disabled.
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
from app.news.analysis import CATEGORIES, DIRECTIONS
from app.news.collector import NewsCollectionDisabled, NewsCollector, reanalyze
from app.news.repository import NewsRepository, QueryTooLarge
from app.news.sources import SOURCES
from app.news.views import (
    ParamError,
    Query,
    instrument_summary_view,
    items_view,
    market_summary_view,
    parse_currency,
    parse_list,
    sources_view,
    window_start,
)

LOCK_NAME = "afa-news-collector"


def _iso(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {text!r}") from None
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamps need a timezone, e.g. 2026-11-01T00:00:00Z")
    return value.astimezone(UTC)


def _score(text: str) -> int:
    value = int(text)
    if not 0 <= value <= 100:
        raise argparse.ArgumentTypeError("scores are 0..100")
    return value


def _dump(obj: Any) -> str:
    return json.dumps(exact_json(obj), indent=2)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.news")
    sub = ap.add_subparsers(dest="cmd", required=True)
    fetch = sub.add_parser("fetch", help="collect the approved sources once (needs AFA_NEWS_ENABLED=true)")
    fetch.add_argument("--sources", help=f"comma-separated subset of AFA_NEWS_SOURCES; known: {','.join(SOURCES)}")
    run = sub.add_parser("run", help="collect repeatedly in the foreground (single instance, Ctrl+C stops)")
    run.add_argument("--interval", type=int, default=600, help="seconds between runs (60..86400)")
    run.add_argument("--duration", type=float, help="stop after this many seconds (default: until stopped)")
    run.add_argument("--sources")
    sub.add_parser("sources", help="the approved sources and their collection state (database only)")
    lst = sub.add_parser("list", help="news known at as_of, as GET /news/items (database only)")
    lst.add_argument("--symbol", help="currency (BTC) or OKX instrument (BTC-USDT-SWAP)")
    lst.add_argument("--direct-only", action="store_true", help="with --symbol: only items naming it")
    lst.add_argument("--hours", type=int, default=24)
    lst.add_argument("--start", type=_iso)
    lst.add_argument("--category", help=f"comma-separated: {','.join(CATEGORIES)}")
    lst.add_argument("--direction", help=f"comma-separated: {','.join(DIRECTIONS)}")
    lst.add_argument("--source")
    lst.add_argument("--min-relevance", type=_score, default=0)
    lst.add_argument("--min-impact", type=_score, default=0)
    lst.add_argument("--min-confidence", type=_score, default=0)
    lst.add_argument("--sort", choices=["newest", "attention"], default="newest")
    lst.add_argument("--rows", type=int, default=20)
    lst.add_argument("--offset", type=int, default=0)
    lst.add_argument("--as-of", type=_iso)
    summ = sub.add_parser("summary", help="news summary, market-wide or for one instrument (database only)")
    summ.add_argument("--symbol", help="OKX instrument (BTC-USDT-SWAP) or currency (BTC)")
    summ.add_argument("--hours", type=int, default=24, help="market-wide window, 1..168")
    summ.add_argument("--as-of", type=_iso)
    an = sub.add_parser("analyze", help="analyse stored revisions that lack an analysis under the current rules")
    an.add_argument("--since", type=_iso, help="only revisions seen at or after this time")
    return ap


def main(argv: list[str] | None = None, *, engine: Any = None, fetcher_factory: Callable[[Any], Any] | None = None,
         okx_factory: Callable[[Any], Any] | None = None, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    repo = NewsRepository(engine)
    now = clock()
    try:
        if args.cmd in ("fetch", "run"):
            return _collect(args, settings, repo, engine, fetcher_factory, okx_factory, sleep, clock)
        if args.cmd == "sources":
            print(_dump(sources_view(repo, settings, now=now)))
            return 0
        if args.cmd == "analyze":
            print(_dump(reanalyze(repo, since=args.since, at=now)))
            return 0
        as_of = args.as_of or now
        if as_of > now:
            raise ParamError("invalid_as_of", "--as-of cannot be in the future")
        if args.cmd == "list":
            if not 1 <= args.rows <= 200 or not 0 <= args.offset <= 10_000:
                raise ParamError("invalid_parameter", "--rows must be 1..200 and --offset 0..10000")
            q = Query(as_of=as_of, start=window_start(as_of, args.hours, args.start),
                      currency=parse_currency(args.symbol), include_market_wide=not args.direct_only,
                      categories=parse_list(args.category, CATEGORIES, "category"),
                      directions=parse_list(args.direction, DIRECTIONS, "direction"),
                      sources=parse_list(args.source, list(SOURCES), "source"), min_relevance=args.min_relevance,
                      min_impact=args.min_impact, min_confidence=args.min_confidence, sort=args.sort,
                      limit=args.rows, offset=args.offset)
            print(_dump(items_view(repo, settings, q)))
            return 0
        if args.symbol:
            currency = parse_currency(args.symbol)
            symbol = args.symbol.strip().upper()
            symbol = symbol if symbol.endswith("-USDT-SWAP") else f"{currency}-USDT-SWAP"
            print(_dump(instrument_summary_view(repo, settings, exchange="okx", symbol=symbol, currency=currency,
                                                as_of=as_of)))
            return 0
        if not 1 <= args.hours <= 168:
            raise ParamError("invalid_parameter", "--hours must be 1..168")
        print(_dump(market_summary_view(repo, settings, as_of=as_of, hours=args.hours)))
        return 0
    except (ParamError, QueryTooLarge) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


def _sources_arg(text: str | None) -> list[str] | None:
    return [s.strip() for s in text.split(",") if s.strip()] if text else None


def _collect(args: argparse.Namespace, settings: Any, repo: NewsRepository, engine: Any,
             fetcher_factory: Callable[[Any], Any] | None, okx_factory: Callable[[Any], Any] | None,
             sleep: Callable[[float], None], clock: Callable[[], datetime]) -> int:
    from app.market_data.stream.lock import SingleInstanceLock

    if not settings.news_enabled:
        print("news collection is disabled (AFA_NEWS_ENABLED=false). Set AFA_NEWS_ENABLED=true to collect "
              "(approved public sources only, no keys).", file=sys.stderr)
        return 3
    if args.cmd == "run" and (not 60 <= args.interval <= 86400 or (args.duration is not None and args.duration <= 0)):
        print("--interval must be 60..86400 and --duration > 0", file=sys.stderr)
        return 2
    if fetcher_factory is None:
        from app.news.fetch import FeedFetcher

        def fetcher_factory(s: Any) -> Any:
            return FeedFetcher(user_agent=s.news_user_agent, timeout_seconds=s.news_request_timeout_seconds,
                               max_bytes=s.news_max_response_bytes,
                               requests_per_minute_per_host=s.news_requests_per_minute_per_host,
                               max_retries=s.news_max_retries)
    if okx_factory is None:
        from app.market_data.exchange import create_adapter

        def okx_factory(s: Any) -> Any:
            return create_adapter(s, "okx")
    lock = SingleInstanceLock(engine, LOCK_NAME)
    if not lock.try_acquire():
        print("another news collector is running (single-instance lock held)", file=sys.stderr)
        return 1
    fetcher, okx = fetcher_factory(settings), okx_factory(settings)
    stop: list[str] = []
    previous = {}
    if args.cmd == "run":
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                previous[sig] = signal.signal(sig, lambda signum, _frame: stop.append(signal.Signals(signum).name))
            except ValueError:  # not the main thread (tests)
                pass
    try:
        collector = NewsCollector(settings, repo, fetcher=fetcher, okx=okx, clock=clock, sleep=sleep)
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
    except NewsCollectionDisabled as exc:  # pragma: no cover - checked above
        print(str(exc), file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        lock.release()
        for resource in (fetcher, okx):
            close = getattr(resource, "close", None)
            if callable(close):
                close()


if __name__ == "__main__":
    raise SystemExit(main())
