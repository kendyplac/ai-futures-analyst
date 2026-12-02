"""Research CLI (Stage 13.5). Nothing here trades or places orders.

    python -m app.research coverage [--symbols BTC-USDT-SWAP,ETH-USDT-SWAP] [--summary]
    python -m app.research oi-check [--symbol BTC-USDT-SWAP] [--days 30]
    python -m app.research collect --symbols A,B [--candles 15m=100,1h=160] [--open-interest 4H=90,1H=60]
                                   [--funding-days 90] [--long-short 1H=60] [--max-items 40]
                                   [--max-requests 3000] [--dry-run]
    python -m app.research collect --resume ID
    python -m app.research collections | collection ID
    python -m app.research protocol
    python -m app.research factors RUN_ID [--segment in_sample|validation]
    python -m app.research experiments RUN_ID          # run the pre-registered experiments on a backtest run
    python -m app.research candidates RUN_ID           # the Stage 13.6 candidate variants (research-candidates-2)
    python -m app.research list [--run-id N] | experiment ID
    python -m app.research oos EXPERIMENT_ID NEW_RUN_ID  # forward out-of-sample of a frozen candidate
    python -m app.research instruments [--stage 5|10|15 | --symbols A,B] [--check [--samples 3] [--interval 10]]
    python -m app.research readiness [--stage 5|10|15 | --symbols A,B]   # Stage 14.1 per-coin admission

``collect`` fetches only what is missing (existing collectors: pagination, rate limits, retries, idempotent saves),
within hard per-item caps; ``--dry-run`` estimates the work from what is stored and fetches nothing; progress is stored
after every item, Ctrl+C leaves the run resumable (``--resume``). Read commands print exactly the JSON of the matching
``GET /research/...`` route. ``instruments --check`` is the only live command besides ``collect``: public contract
specifications and order books, stored in ``instrument_checks``. Exit codes: 0 ok; 1 exchange error; 2 invalid
arguments, unknown id or no database; 3 collection disabled; 130 interrupted.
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
from app.market_data.errors import ExchangeError
from app.research.views import (
    ParamError,
    collection_view,
    collections_view,
    coverage_view,
    experiment_view,
    experiments_view,
    factors_view,
    oi_check_view,
    protocol_view,
)
from app.signals.service import InvalidRequest, parse_symbols


def _pairs(text: str) -> dict[str, int]:
    out = {}
    for part in (p.strip() for p in text.split(",") if p.strip()):
        key, _, days = part.partition("=")
        try:
            out[key.strip()] = int(days)
        except ValueError:
            raise argparse.ArgumentTypeError(f"use SERIES=DAYS, e.g. 15m=100 (got {part!r})") from None
    return out


def _dump(obj: Any) -> str:
    return json.dumps(exact_json(obj), indent=2)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.research")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cv = sub.add_parser("coverage", help="stored history and quality, as GET /research/coverage")
    cv.add_argument("--symbols", default="BTC-USDT-SWAP,ETH-USDT-SWAP")
    cv.add_argument("--summary", action="store_true", help="only the one-line-per-series table")
    oi = sub.add_parser("oi-check", help="4H open interest derived from 1H vs native, as GET /research/oi-4h-check")
    oi.add_argument("--symbol", default="BTC-USDT-SWAP")
    oi.add_argument("--days", type=int, default=30)
    co = sub.add_parser("collect", help="planned, resumable historical collection (--dry-run: plan only)")
    co.add_argument("--symbols")
    co.add_argument("--candles", type=_pairs, default={})
    co.add_argument("--open-interest", type=_pairs, default={})
    co.add_argument("--funding-days", type=int)
    co.add_argument("--long-short", type=_pairs, default={})
    co.add_argument("--max-items", type=int)
    co.add_argument("--max-requests", type=int)
    co.add_argument("--dry-run", action="store_true")
    co.add_argument("--resume", type=int, help="continue an interrupted / failed / partial collection run")
    sub.add_parser("collections")
    sub.add_parser("collection").add_argument("run_id", type=int)
    sub.add_parser("protocol")
    fa = sub.add_parser("factors")
    fa.add_argument("run_id", type=int)
    fa.add_argument("--segment")
    sub.add_parser("experiments", help="run the pre-registered experiments on a completed run").add_argument(
        "run_id", type=int)
    sub.add_parser("candidates", help="run the pre-registered Stage 13.6 candidate variants on a completed run"
                   ).add_argument("run_id", type=int)
    ls = sub.add_parser("list")
    ls.add_argument("--run-id", type=int)
    sub.add_parser("experiment").add_argument("experiment_id", type=int)
    oo = sub.add_parser("oos")
    oo.add_argument("experiment_id", type=int)
    oo.add_argument("new_run_id", type=int)
    ins = sub.add_parser("instruments", help="stored instrument checks; --check runs a LIVE public check and stores "
                                             "it (as GET /research/instruments)")
    ins.add_argument("--symbols")
    ins.add_argument("--stage", type=int, choices=[5, 10, 15])
    ins.add_argument("--check", action="store_true", help="fetch specifications and order books now (public data)")
    ins.add_argument("--samples", type=int, default=3)
    ins.add_argument("--interval", type=float, default=10.0, help="seconds between book snapshots")
    rd = sub.add_parser("readiness", help="per-coin admission for paper trading (as GET /research/readiness)")
    rd.add_argument("--symbols")
    rd.add_argument("--stage", type=int, choices=[5, 10, 15])
    return ap


def _collect(args: argparse.Namespace, engine: Any, settings: Any, clock: Callable[[], datetime],
             executors: dict[str, Any] | None) -> int:
    from app.research.collect import (
        CollectionRepository,
        PlanError,
        build_plan,
        default_executors,
        dry_run,
        execute,
    )

    repo = CollectionRepository(engine)
    if args.resume is None and not args.dry_run and not settings.derivatives_enabled and (
            args.open_interest or args.funding_days or args.long_short):
        print("derivatives collection is disabled (AFA_DERIVATIVES_ENABLED=false)", file=sys.stderr)
        return 3
    try:
        if args.resume is not None:
            if repo.get(args.resume) is None:
                print("no such collection run", file=sys.stderr)
                return 2
            repo.reopen(args.resume, now=clock())
            run_id = args.resume
        else:
            symbols = parse_symbols(args.symbols, settings)
            limits = {k: v for k, v in (("max_items", args.max_items),
                                        ("max_estimated_requests", args.max_requests)) if v is not None}
            items, limits = build_plan(symbols=symbols, candles=args.candles, open_interest=args.open_interest,
                                       funding_days=args.funding_days, long_short=args.long_short, limits=limits)
            plan = dry_run(engine, items, limits, now=clock())
            if args.dry_run:
                print(_dump(plan))
                return 0
            if not plan["within_limits"]:
                print(f"estimated {plan['estimated_requests']} requests > max_estimated_requests "
                      f"{limits['max_estimated_requests']}: reduce the plan or raise --max-requests", file=sys.stderr)
                return 2
            run_id = repo.create(now=clock(), exchange="okx", items=items, limits=limits,
                                 source={"exchange": "okx", "collectors": "app.market_data / app.derivatives",
                                         "estimated_requests": plan["estimated_requests"]})

        def progress(n: int, total: int, state: dict[str, Any]) -> None:
            print(f"collect {n}/{total}: {state['status']} (+{state.get('inserted', 0)})", file=sys.stderr, flush=True)

        try:
            out = execute(engine, run_id, executors=executors or default_executors(engine, settings), clock=clock,
                          progress_cb=progress)
        except KeyboardInterrupt:
            print(f"interrupted: resume with --resume {run_id}", file=sys.stderr)
            return 130
        print(_dump(out))
        return 0
    except (PlanError, InvalidRequest, RuntimeError) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


def _instruments(args: argparse.Namespace, engine: Any, settings: Any, clock: Callable[[], datetime],
                 sleep: Callable[[float], None], adapter: Any = None) -> int:
    from app.research import instruments as ins

    symbols = ins.symbols_for(args.stage, parse_symbols(args.symbols, settings) if args.symbols else None)
    if args.cmd == "readiness":
        print(_dump(ins.readiness_view(engine, symbols=symbols, now=clock())))
        return 0
    if args.check:
        if not settings.derivatives_enabled:
            print("live checks call OKX: set AFA_DERIVATIVES_ENABLED=true (public market data only, no keys)",
                  file=sys.stderr)
            return 3
        from app.market_data.exchange import create_adapter

        adapter = adapter or create_adapter(settings, "okx")
        try:
            rows = ins.run_check(adapter, symbols, samples=args.samples, interval_seconds=args.interval,
                                 sleep=sleep, clock=clock)
        finally:
            getattr(adapter, "close", lambda: None)()
        ins.store_checks(engine, rows)
    print(_dump(ins.checks_view(engine, symbols=symbols)))
    return 0


def main(argv: list[str] | None = None, *, engine: Any = None, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
         executors: dict[str, Any] | None = None, sleep: Callable[[float], None] | None = None) -> int:
    import time

    sleep = sleep or time.sleep
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    if args.cmd == "protocol":
        print(_dump(protocol_view()))
        return 0
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    try:
        if args.cmd == "collect":
            return _collect(args, engine, settings, clock, executors)
        if args.cmd == "coverage":
            view = coverage_view(engine, symbols=parse_symbols(args.symbols, settings), now=clock())
            print(_dump(view["summary"] if args.summary else view))
            return 0
        if args.cmd == "oi-check":
            sym = parse_symbols(args.symbol, settings)
            if len(sym) != 1:
                raise ParamError("invalid_symbol", "give exactly one symbol")
            print(_dump(oi_check_view(engine, symbol=sym[0], days=args.days, as_of=clock())))
            return 0
        if args.cmd == "collections":
            print(_dump(collections_view(engine)))
            return 0
        if args.cmd == "list":
            print(_dump(experiments_view(engine, run_id=args.run_id)))
            return 0
        if args.cmd == "experiments":
            from app.research.experiments import run_experiments

            rows = run_experiments(engine, args.run_id, clock=clock)
            print(_dump({"run_id": args.run_id, "experiments": [
                {k: r[k] for k in ("key", "status")} | {"reasons": r["results"]["verdict_reasons"]} for r in rows]}))
            return 0
        if args.cmd == "candidates":
            from app.research.variants import run_variants

            rows = run_variants(engine, settings, args.run_id, clock=clock)
            print(_dump({"run_id": args.run_id, "rules_version": rows[0]["rules_version"], "variants": [
                {k: r[k] for k in ("key", "status")} | {"reasons": r["results"]["verdict_reasons"]} for r in rows]}))
            return 0
        if args.cmd == "oos":
            from app.research.experiments import forward_oos

            print(_dump(forward_oos(engine, args.experiment_id, args.new_run_id)))
            return 0
        if args.cmd in ("instruments", "readiness"):
            return _instruments(args, engine, settings, clock, sleep)
        view = {"collection": lambda: collection_view(engine, args.run_id),
                "experiment": lambda: experiment_view(engine, args.experiment_id),
                "factors": lambda: factors_view(engine, args.run_id, segment=args.segment)}[args.cmd]()
        if view is None:
            print("not found", file=sys.stderr)
            return 2
        print(_dump(view))
        return 0
    except (ParamError, InvalidRequest, ValueError) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2
    except ExchangeError as exc:  # e.g. the exchange is unreachable during a live check: say so, exit 1
        print(f"exchange error: {exc.category.value}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
