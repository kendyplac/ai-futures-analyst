"""AI analyst CLI (Stage 10). One-shot commands; nothing is scheduled.

    python -m app.ai_analyst classify-news [--limit N] [--dry-run]
    python -m app.ai_analyst commentary --symbol BTC-USDT-SWAP [--timeframe 1H] [--as-of ISO] [--dry-run]
    python -m app.ai_analyst classifications [--hours 72] [--category c] [--importance high] [--agreement disagree]
                                            [--rows 50] [--offset 0] [--as-of ISO]
    python -m app.ai_analyst item ID [--as-of ISO]
    python -m app.ai_analyst commentaries --symbol BTC-USDT-SWAP [--history 10] [--as-of ISO]
    python -m app.ai_analyst runs [--hours 24] [--kind k] [--status s] [--rows 100] [--offset 0] [--as-of ISO]
    python -m app.ai_analyst status

``classify-news`` and ``commentary`` send requests to the language model (Anthropic API, within the cost limits) and
need AFA_AI_ENABLED=true and credentials; with ``--dry-run`` they print the exact requests without sending anything
(no flag, no credentials needed). All other commands only read the database and print the same JSON as the
matching ``GET /ai/...`` route.
Exit codes: 0 ok; 1 a request failed, was refused, rejected or not sent (budget), nothing usable to comment on, or
another AI job holds the lock; 2 invalid arguments, an unknown item or no database; 3 AI requests disabled.
"""

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.ai_analyst.repository import AiRepository, QueryTooLarge
from app.ai_analyst.schemas import LEVELS
from app.ai_analyst.service import (
    AiDisabled,
    InvalidRequest,
    classify_news,
    generate_commentary,
)
from app.ai_analyst.views import (
    AGREEMENT,
    KINDS,
    RUN_STATUSES,
    ClassificationQuery,
    ParamError,
    classifications_view,
    commentary_view,
    item_view,
    parse_list,
    runs_view,
    status_view,
)
from app.config import get_settings
from app.core.logging import configure_logging
from app.derivatives.api import exact_json
from app.news.analysis import CATEGORIES as NEWS_CATEGORIES

LOCK_NAME = "afa-ai-analyst"
OK_STATUSES = ("ok", "partial", "dry_run")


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
    ap = argparse.ArgumentParser(prog="python -m app.ai_analyst")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cn = sub.add_parser("classify-news", help="classify recent news revisions with the model (needs AFA_AI_ENABLED)")
    cn.add_argument("--limit", type=int, help="at most this many items (capped by AFA_AI_NEWS_MAX_ITEMS_PER_RUN)")
    cn.add_argument("--dry-run", action="store_true", help="print the requests; send nothing")
    cm = sub.add_parser("commentary", help="write a commentary on one instrument with the model (needs AFA_AI_ENABLED)")
    cm.add_argument("--symbol", required=True, help="OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    cm.add_argument("--timeframe", default="1H", help="OKX bar size of the derivatives inputs")
    cm.add_argument("--as-of", type=_iso, help="input time (default now; at most AFA_AI_COMMENTARY_MAX_AS_OF_AGE_SECONDS old)")
    cm.add_argument("--dry-run", action="store_true", help="print the inputs and the request; send nothing")
    cl = sub.add_parser("classifications", help="stored classifications, as GET /ai/news/classifications")
    cl.add_argument("--hours", type=int, default=72)
    cl.add_argument("--category", help=f"comma-separated: {','.join(NEWS_CATEGORIES)}")
    cl.add_argument("--importance", help=f"comma-separated: {','.join(LEVELS)}")
    cl.add_argument("--agreement", help=f"comma-separated: {','.join(AGREEMENT)}")
    cl.add_argument("--rows", type=int, default=50)
    cl.add_argument("--offset", type=int, default=0)
    cl.add_argument("--as-of", type=_iso)
    it = sub.add_parser("item", help="classifications of one news item, as GET /ai/news/items/{item_id}")
    it.add_argument("item_id", type=int)
    it.add_argument("--as-of", type=_iso)
    cs = sub.add_parser("commentaries", help="stored commentary, as GET /ai/commentary/okx/{symbol}")
    cs.add_argument("--symbol", required=True)
    cs.add_argument("--history", type=int, default=10)
    cs.add_argument("--as-of", type=_iso)
    rn = sub.add_parser("runs", help="model requests with tokens and estimated cost, as GET /ai/runs")
    rn.add_argument("--hours", type=int, default=24)
    rn.add_argument("--kind", help=f"comma-separated: {','.join(KINDS)}")
    rn.add_argument("--status", help=f"comma-separated: {','.join(RUN_STATUSES)}")
    rn.add_argument("--rows", type=int, default=100)
    rn.add_argument("--offset", type=int, default=0)
    rn.add_argument("--as-of", type=_iso)
    sub.add_parser("status", help="configuration, budget use and credentials (names only), as GET /ai/status")
    return ap


def main(argv: list[str] | None = None, *, engine: Any = None, llm_factory: Callable[[Any], Any] | None = None,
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
    repo = AiRepository(engine)
    now = clock()
    try:
        if args.cmd in ("classify-news", "commentary"):
            return _generate(args, settings, engine, repo, llm_factory, clock)
        if args.cmd == "status":
            print(_dump(status_view(repo, settings, now=now)))
            return 0
        as_of = args.as_of or now
        if as_of > now:
            raise ParamError("invalid_as_of", "--as-of cannot be in the future")
        if args.cmd == "classifications":
            q = ClassificationQuery(as_of=as_of, hours=args.hours,
                                    categories=parse_list(args.category, NEWS_CATEGORIES, "category"),
                                    importance=parse_list(args.importance, LEVELS, "importance"),
                                    agreement=parse_list(args.agreement, AGREEMENT, "agreement"),
                                    limit=args.rows, offset=args.offset)
            print(_dump(classifications_view(repo, settings, q)))
            return 0
        if args.cmd == "item":
            view = item_view(repo, settings, args.item_id, as_of) if args.item_id >= 1 else None
            if view is None:
                print("no such news item known at as_of", file=sys.stderr)
                return 2
            print(_dump(view))
            return 0
        if args.cmd == "commentaries":
            symbol = args.symbol.strip().upper()
            if not symbol.endswith("-USDT-SWAP"):
                raise ParamError("invalid_symbol", "symbol must be an OKX USDT perpetual, e.g. BTC-USDT-SWAP")
            print(_dump(commentary_view(repo, settings, exchange="okx", symbol=symbol, as_of=as_of,
                                        history=args.history)))
            return 0
        print(_dump(runs_view(repo, settings, as_of=as_of, hours=args.hours, kinds=parse_list(args.kind, KINDS, "kind"),
                              statuses=parse_list(args.status, RUN_STATUSES, "status"), limit=args.rows,
                              offset=args.offset)))
        return 0
    except (ParamError, InvalidRequest, QueryTooLarge) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


def _generate(args: argparse.Namespace, settings: Any, engine: Any, repo: AiRepository,
              llm_factory: Callable[[Any], Any] | None, clock: Callable[[], datetime]) -> int:
    from app.market_data.stream.lock import SingleInstanceLock

    if not args.dry_run and not settings.ai_enabled:
        print("AI requests are disabled (AFA_AI_ENABLED=false). Set AFA_AI_ENABLED=true and configure credentials to "
              "send requests, or use --dry-run to see them without sending.", file=sys.stderr)
        return 3
    if args.cmd == "classify-news" and args.limit is not None and args.limit < 1:
        raise InvalidRequest("invalid_parameter", "--limit must be >= 1")
    if args.dry_run:
        llm = None  # nothing is sent: no client, no credentials
    else:
        from app.ai_analyst.llm import default_factory

        llm = (llm_factory or default_factory)(settings)
    lock = SingleInstanceLock(engine, LOCK_NAME) if not args.dry_run else None
    if lock is not None and not lock.try_acquire():
        print("another AI analyst job is running (single-instance lock held)", file=sys.stderr)
        return 1
    try:
        if args.cmd == "classify-news":
            report = classify_news(settings, repo, llm, clock=clock, limit=args.limit, dry_run=args.dry_run)
            print(_dump(report))
            return 0 if all(i["status"] in OK_STATUSES for i in report["items"]) and not report["stopped"] else 1
        report = generate_commentary(settings, engine, repo, llm, symbol=args.symbol, timeframe=args.timeframe,
                                     as_of=args.as_of, clock=clock, dry_run=args.dry_run)
        print(_dump(report))
        return 0 if report["status"] in OK_STATUSES else 1
    except AiDisabled as exc:  # pragma: no cover - checked above
        print(str(exc), file=sys.stderr)
        return 3
    finally:
        if lock is not None:
            lock.release()
        close = getattr(llm, "close", None)
        if callable(close):
            close()


if __name__ == "__main__":
    raise SystemExit(main())
