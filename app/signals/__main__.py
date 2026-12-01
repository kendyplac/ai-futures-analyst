"""Signals CLI (Stages 11-12). One-shot commands; nothing is scheduled, nothing is traded.

Timeframes: 5m, 15m (Stage 12, experimental short-timeframe rules), 1H, 4H (Stage 11 rules); 1h / 4h are accepted.

    python -m app.signals generate --symbols BTC-USDT-SWAP,ETH-USDT-SWAP [--timeframe 1H] [--as-of ISO] [--dry-run]
    python -m app.signals latest [--symbols A,B] [--timeframe 1H] [--as-of ISO]
    python -m app.signals history --symbol BTC-USDT-SWAP [--timeframe 1H] [--start ISO] [--end ISO]
                                  [--decision LONG,SHORT,NO_TRADE] [--rows 100] [--offset 0] [--as-of ISO]
    python -m app.signals show ID [--as-of ISO]
    python -m app.signals explain ID [--as-of ISO]
    python -m app.signals verify ID [--as-of ISO]
    python -m app.signals rules [--timeframe 5m]

``generate`` reads the stored data (no network) at one ``as_of``, scores it and stores the signals (``--dry-run``: only
prints them). All other commands only read and print the same JSON as the matching ``GET /signals/...`` route.
Exit codes: 0 ok (NO TRADE is a result, not an error); 1 a verification failed; 2 invalid arguments, an unknown
signal or no database.
"""

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.config import get_settings
from app.core.logging import configure_logging
from app.derivatives.api import exact_json
from app.signals.repository import QueryTooLarge, SignalRepository
from app.signals.rules import TIMEFRAMES, normalize_timeframe
from app.signals.service import InvalidRequest, check_timeframe, generate, parse_symbols
from app.signals.views import (
    ParamError,
    explanation_view,
    history_view,
    latest_view,
    parse_decisions,
    rules_view,
    signal_view,
    verify_view,
)


def _iso(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {text!r}") from None
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamps need a timezone, e.g. 2026-11-01T00:00:00Z")
    return value.astimezone(UTC)


def _timeframe(text: str) -> str:
    canonical = normalize_timeframe(text)
    if canonical is None:
        raise argparse.ArgumentTypeError(f"timeframe must be one of {list(TIMEFRAMES)} (1h / 4h accepted)")
    return canonical


def _dump(obj: Any) -> str:
    return json.dumps(exact_json(obj), indent=2)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.signals")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="score the stored data at one as_of and store the signals")
    g.add_argument("--symbols", required=True, help="comma-separated OKX USDT perpetuals")
    g.add_argument("--timeframe", default="1H", type=_timeframe, help="5m, 15m, 1H or 4H (default 1H)")
    g.add_argument("--as-of", type=_iso, help="default now; never in the future")
    g.add_argument("--dry-run", action="store_true", help="print the signals with their inputs; store nothing")
    lt = sub.add_parser("latest", help="newest signal per instrument, as GET /signals/latest")
    lt.add_argument("--symbols")
    lt.add_argument("--timeframe", type=_timeframe)
    lt.add_argument("--as-of", type=_iso)
    h = sub.add_parser("history", help="signals of one instrument, as GET /signals/history")
    h.add_argument("--symbol", required=True)
    h.add_argument("--timeframe", type=_timeframe)
    h.add_argument("--start", type=_iso)
    h.add_argument("--end", type=_iso)
    h.add_argument("--decision")
    h.add_argument("--rows", type=int, default=100)
    h.add_argument("--offset", type=int, default=0)
    h.add_argument("--as-of", type=_iso)
    for name, help_text in (("show", "one signal with inputs, as GET /signals/{id}"),
                            ("explain", "why this decision, as GET /signals/{id}/explanation"),
                            ("verify", "re-compute from the stored inputs, as GET /signals/{id}/verify")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("signal_id", type=int)
        p.add_argument("--as-of", type=_iso)
    ru = sub.add_parser("rules", help="current rules and thresholds, as GET /signals/rules")
    ru.add_argument("--timeframe", type=_timeframe, help="5m / 15m: the short-timeframe rules")
    return ap


def main(argv: list[str] | None = None, *, engine: Any = None,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    if args.cmd == "rules":
        print(_dump(rules_view(settings, args.timeframe)))
        return 0
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    repo = SignalRepository(engine)
    now = clock()
    try:
        if args.cmd == "generate":
            report = generate(engine, settings, symbols=parse_symbols(args.symbols, settings), timeframe=args.timeframe,
                              as_of=args.as_of, clock=clock, dry_run=args.dry_run)
            print(_dump(report))
            return 0
        as_of = args.as_of or now
        if as_of > now:
            raise ParamError("invalid_as_of", "--as-of cannot be in the future")
        if args.cmd == "latest":
            symbols = parse_symbols(args.symbols, settings) if args.symbols else []
            print(_dump(latest_view(repo, settings, as_of=as_of, symbols=symbols, timeframe=args.timeframe)))
            return 0
        if args.cmd == "history":
            symbol = parse_symbols(args.symbol, settings)
            if len(symbol) != 1:
                raise InvalidRequest("invalid_symbol", "give exactly one symbol")
            print(_dump(history_view(repo, settings, as_of=as_of, symbol=symbol[0],
                                     timeframe=check_timeframe(args.timeframe) if args.timeframe else None,
                                     start=args.start, end=args.end, decisions=parse_decisions(args.decision),
                                     limit=args.rows, offset=args.offset)))
            return 0
        build = {"show": signal_view, "explain": explanation_view, "verify": verify_view}[args.cmd]
        view = build(repo, args.signal_id, as_of=as_of) if args.signal_id >= 1 else None
        if view is None:
            print("no such signal known at as_of", file=sys.stderr)
            return 2
        print(_dump(view))
        return 1 if args.cmd == "verify" and view["verified"] is False else 0
    except (ParamError, InvalidRequest, QueryTooLarge) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
