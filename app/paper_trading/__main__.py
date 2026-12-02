"""Forward-test (paper trading) CLI (Stage 14). SIMULATED only: no command here can place an order.

Write commands (CLI only):

    python -m app.paper_trading freeze forward-candidate-1     # store a version's configuration (immutable)
    python -m app.paper_trading start forward-candidate-1      # open a forward run (decisions after now)
    python -m app.paper_trading tick [--no-collect]            # one bounded cycle: collect, decide, simulate
    python -m app.paper_trading loop --interval 300 --max-ticks 288 [--max-failures 3] [--no-collect]
    python -m app.paper_trading stop RUN_ID --reason "..."     # end the evaluation period (final)
    python -m app.paper_trading backup --to FILE               # SQLite online copy, verified (PostgreSQL: pg_dump)

Read commands (identical JSON to ``GET /paper/...``; ``positions`` is ``GET /paper/runs/{id}/book``):

    python -m app.paper_trading status | health | ticks [--limit N]
    python -m app.paper_trading strategies | strategy VERSION | runs | run ID
    python -m app.paper_trading positions ID [--status open|closed|cancelled|conflict|all] | trades ID
    python -m app.paper_trading decisions ID [--outcome LONG|SHORT|NO_TRADE] [--symbol S] [--timeframe TF]
                                             [--limit N] [--offset N]
    python -m app.paper_trading no-trade ID | metrics ID | breakdown ID | equity ID | evaluation ID

Exit codes: 0 ok; 2 invalid arguments / unknown id / no database; 3 refused (strategy integrity, an active run, a
tick already running, collection disabled); 4 tick partial or failed; 130 interrupted.
"""

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.config import get_settings
from app.core.logging import configure_logging
from app.derivatives.api import exact_json
from app.paper_trading import views as v

log = logging.getLogger("app.paper_trading")


def _dump(obj: Any) -> str:
    return json.dumps(exact_json(obj), indent=2)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.paper_trading", description="SIMULATED forward testing")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze").add_argument("version")
    sub.add_parser("start").add_argument("version")
    t = sub.add_parser("tick")
    t.add_argument("--no-collect", action="store_true")
    lo = sub.add_parser("loop")
    lo.add_argument("--interval", type=int, default=300)
    lo.add_argument("--max-ticks", type=int, required=True)
    lo.add_argument("--max-failures", type=int, default=3)
    lo.add_argument("--no-collect", action="store_true")
    st = sub.add_parser("stop")
    st.add_argument("run_id", type=int)
    st.add_argument("--reason", required=True)
    sub.add_parser("backup").add_argument("--to", required=True, dest="target")
    for name in ("status", "health", "strategies", "runs"):
        sub.add_parser(name)
    sub.add_parser("ticks").add_argument("--limit", type=int, default=50)
    sub.add_parser("strategy").add_argument("version")
    for name in ("run", "trades", "no-trade", "metrics", "breakdown", "equity", "evaluation"):
        sub.add_parser(name).add_argument("run_id", type=int)
    ps = sub.add_parser("positions")
    ps.add_argument("run_id", type=int)
    ps.add_argument("--status")
    ds = sub.add_parser("decisions")
    ds.add_argument("run_id", type=int)
    ds.add_argument("--outcome")
    ds.add_argument("--symbol")
    ds.add_argument("--timeframe")
    ds.add_argument("--limit", type=int, default=100)
    ds.add_argument("--offset", type=int, default=0)
    return p


def _read(args: argparse.Namespace, engine: Any, now: datetime) -> Any:
    c = args.cmd
    if c == "status":
        return v.status_view(engine, now=now)
    if c == "health":
        return v.health_view(engine, now=now)
    if c == "ticks":
        return v.ticks_view(engine, limit=args.limit)
    if c == "strategies":
        return v.strategies_view(engine)
    if c == "strategy":
        return v.strategy_view(engine, args.version)
    if c == "runs":
        return v.runs_view(engine)
    if c == "run":
        return v.run_view(engine, args.run_id)
    if c == "positions":
        return v.positions_view(engine, args.run_id, status=args.status)
    if c == "trades":
        return v.trades_view(engine, args.run_id)
    if c == "decisions":
        return v.decisions_view(engine, args.run_id, outcome=args.outcome, symbol=args.symbol,
                                timeframe=args.timeframe, limit=args.limit, offset=args.offset)
    if c == "no-trade":
        return v.no_trade_view(engine, args.run_id)
    if c == "metrics":
        return v.metrics_view(engine, args.run_id)
    if c == "breakdown":
        return v.breakdown_view(engine, args.run_id)
    if c == "equity":
        return v.equity_view(engine, args.run_id)
    if c == "evaluation":
        return v.evaluation_view(engine, args.run_id, now=now)
    raise AssertionError(c)


def main(argv: list[str] | None = None, *, engine: Any = None, clock: Callable[[], datetime] | None = None,
         executors: dict[str, Any] | None = None, evaluator: Callable[..., dict[str, Any]] | None = None,
         sleep: Callable[[float], None] = time.sleep) -> int:
    from app.paper_trading import engine as pe
    from app.paper_trading.strategies import StrategyError

    configure_logging()
    args = _parser().parse_args(argv)
    settings = get_settings()
    clock = clock or (lambda: datetime.now(UTC))
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("no database configured (AFA_DATABASE_URL)", file=sys.stderr)
        return 2
    try:
        if args.cmd == "freeze":
            print(_dump(pe.freeze(engine, settings, args.version, now=clock())))
            return 0
        if args.cmd == "start":
            print(_dump(pe.start_run(engine, args.version, now=clock())))
            return 0
        if args.cmd == "stop":
            print(_dump(pe.stop_run(engine, args.run_id, now=clock(), reason=args.reason)))
            return 0
        if args.cmd == "tick":
            out = pe.tick(engine, settings, clock=clock, collect=not args.no_collect, executors=executors,
                          evaluator=evaluator)
            print(_dump(out))
            return 0 if out["status"] == "completed" else 4
        if args.cmd == "loop":
            return _loop(args, engine, settings, clock, executors, evaluator, sleep)
        if args.cmd == "backup":
            from app.paper_trading.backup import BackupError, backup

            try:
                out = backup(engine, args.target, now=clock())
            except BackupError as exc:
                print(f"refused: {exc}", file=sys.stderr)
                return 3
            print(_dump(out))
            return 0 if out["status"] == "verified" else 4
        print(_dump(_read(args, engine, clock())))
        return 0
    except (v.ParamError, ValueError) as exc:
        if isinstance(exc, StrategyError):
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except pe.PaperError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("interrupted: the next tick resumes where this one stopped", file=sys.stderr)
        return 130


def _loop(args: argparse.Namespace, engine: Any, settings: Any, clock: Callable[[], datetime],
          executors: dict[str, Any] | None, evaluator: Callable[..., dict[str, Any]] | None,
          sleep: Callable[[float], None]) -> int:
    """A BOUNDED repetition of ``tick``: at most ``--max-ticks``, stops (exit 4) after ``--max-failures``
    consecutive non-completed ticks and (exit 3) when no forward run is active - it never fails silently and never
    runs forever."""
    from app.paper_trading import engine as pe

    if not 60 <= args.interval <= 3600 or not 1 <= args.max_ticks <= 100000 or not 1 <= args.max_failures <= 100:
        print("error: --interval 60..3600, --max-ticks 1..100000, --max-failures 1..100", file=sys.stderr)
        return 2
    failures = 0
    for n in range(1, args.max_ticks + 1):
        started = time.monotonic()
        out: dict[str, Any] = {}
        try:
            out = pe.tick(engine, settings, clock=clock, collect=not args.no_collect, executors=executors,
                          evaluator=evaluator)
            status = out["status"]
        except pe.PaperError as exc:  # another tick is running: not a failure of this one
            log.warning("tick %s skipped: %s", n, exc)
            status = "skipped"
        except Exception as exc:  # noqa: BLE001 - recorded in paper_ticks by tick(); counted here
            log.error("tick %s failed: %s", n, exc)
            status = "failed"
        failures = failures + 1 if status in ("failed", "partial") else 0
        print(json.dumps({"tick": n, "status": status, "consecutive_failures": failures,
                          "time": clock().isoformat()}), flush=True)
        if status != "skipped" and out.get("active_runs") == 0:
            print("stopping: there is no active forward run (start one, or see `python -m app.paper_trading runs`)",
                  file=sys.stderr)
            return 3
        if failures >= args.max_failures:
            print(f"stopping: {failures} consecutive ticks did not complete (see `python -m app.paper_trading "
                  "health`)", file=sys.stderr)
            return 4
        if n < args.max_ticks:
            sleep(max(0.0, args.interval - (time.monotonic() - started)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
