"""Backtesting CLI (Stage 13). Hypothetical simulations on stored data; nothing is traded, no order is placed.

    python -m app.backtesting run --symbols BTC-USDT-SWAP --timeframes 1H,15m --start ISO --end ISO
        [--in-sample-end ISO [--validation-end ISO]] [--walk-forward-days N]
        [--capital 10000] [--risk-percent 0.5] [--leverage 2] [--max-positions 3] [--max-exposure 300]
        [--instrument SYMBOL=CONTRACT_VALUE,LOT_SIZE[,MIN_SIZE[,TICK_SIZE]] ... | --fractional-units]
        [--exit-fractions 0.5,0.25,0.25] [--max-holding '{"1H": 48}'] [--step-bars 1]
        [--costs '{"base": {"slippage_bps": 4}}'] [--macro-mode unavailable|strict] [--ai-mode disabled|point_in_time]
        [--signal-overrides JSON] [--risk-overrides JSON] [--seed 13] [--dry-run]
    python -m app.backtesting list [--status completed] [--rows 50]
    python -m app.backtesting show ID | metrics ID [--scenario base] [--segment out_of_sample]
    # out_of_sample = the stored name of the later, held-out period of the same history: NOT an independent
    # out-of-sample test (every response says so: segment_label, independent_out_of_sample = false)
    python -m app.backtesting trades ID [--scenario] [--segment] [--rows 100] [--offset 0]
    python -m app.backtesting decisions ID [--symbol] [--timeframe] [--segment] [--rows] [--offset]
    python -m app.backtesting equity ID [--scenario] [--segment] | analysis ID
    python -m app.backtesting compare ID ID [...] [--scenario] [--segment]
    python -m app.backtesting verify ID [--replay]
    python -m app.backtesting config

``run`` reads the stored data only (no network): sync candles and backfill derivatives first. Progress goes to
stderr; Ctrl+C stops it safely (the run is recorded as interrupted, no partial results are stored). The read commands
print exactly the JSON of the matching ``GET /backtests/...`` route. Exit codes: 0 ok; 1 a verification failed;
2 invalid arguments, an unknown run or no database; 130 interrupted.
"""

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.backtesting.config import ConfigError, build
from app.backtesting.repository import BacktestRepository
from app.backtesting.views import (
    ParamError,
    analysis_view,
    compare_view,
    config_view,
    decisions_view,
    equity_view,
    metrics_view,
    run_view,
    runs_view,
    trades_view,
    verify_view,
)
from app.config import get_settings
from app.core.logging import configure_logging
from app.derivatives.api import exact_json


def _iso(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {text!r}") from None
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamps need a timezone, e.g. 2026-11-01T00:00:00Z")
    return value.astimezone(UTC)


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not valid JSON: {text[:60]!r}") from None


def _csv(text: str) -> list[str]:
    return [x.strip() for x in text.split(",") if x.strip()]


def _instrument(text: str) -> tuple[str, dict[str, str]]:
    symbol, _, values = text.partition("=")
    parts = _csv(values)
    if not symbol or not 2 <= len(parts) <= 4:
        raise argparse.ArgumentTypeError("use SYMBOL=CONTRACT_VALUE,LOT_SIZE[,MIN_SIZE[,TICK_SIZE]]")
    keys = ("contract_value", "lot_size", "min_size", "tick_size")
    return symbol.strip().upper(), dict(zip(keys, parts, strict=False))


def _dump(obj: Any) -> str:
    return json.dumps(exact_json(obj), indent=2)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.backtesting")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="replay and simulate a period; store the run (--dry-run: print only)")
    r.add_argument("--symbols", type=_csv, required=True)
    r.add_argument("--timeframes", type=_csv, required=True, help="5m, 15m, 1H, 4H (1h / 4h accepted)")
    r.add_argument("--start", type=_iso, required=True)
    r.add_argument("--end", type=_iso, required=True)
    r.add_argument("--in-sample-end", type=_iso)
    r.add_argument("--validation-end", type=_iso)
    r.add_argument("--walk-forward-days", type=int)
    r.add_argument("--capital", help="HYPOTHETICAL starting capital of the simulation (default 10000)")
    r.add_argument("--risk-percent", help="risk per trade, %% of equity (default 0.5; at most the risk engine's)")
    r.add_argument("--leverage", help="leverage setting: caps notional and margin (default: none)")
    r.add_argument("--max-positions", type=int)
    r.add_argument("--max-exposure", help="summed notional, %% of equity (default 300)")
    r.add_argument("--instrument", type=_instrument, action="append", default=[],
                   help="a contract specification, e.g. BTC-USDT-SWAP=0.01,0.01,0.01,0.1 (from the exchange)")
    r.add_argument("--instrument-source", help="where the specifications come from (stored with the run)")
    r.add_argument("--fractional-units", action="store_true",
                   help="HYPOTHETICAL: fractional base-asset quantities (1e-8), no lot constraints")
    r.add_argument("--exit-fractions", type=lambda t: [float(x) for x in _csv(t)])
    r.add_argument("--max-holding", type=_json, help='bars per timeframe, e.g. {"1H": 48}')
    r.add_argument("--step-bars", type=int)
    r.add_argument("--costs", type=_json, help='scenario overrides, e.g. {"base": {"slippage_bps": 4}}')
    r.add_argument("--macro-mode", choices=["unavailable", "strict"])
    r.add_argument("--ai-mode", choices=["disabled", "point_in_time"])
    r.add_argument("--signal-overrides", type=_json)
    r.add_argument("--risk-overrides", type=_json)
    r.add_argument("--seed", type=int)
    r.add_argument("--bootstrap", type=int)
    r.add_argument("--max-decisions", type=int)
    r.add_argument("--dry-run", action="store_true", help="print the results; store nothing")
    ls = sub.add_parser("list", help="stored runs, as GET /backtests/runs")
    ls.add_argument("--status")
    ls.add_argument("--rows", type=int, default=50)
    ls.add_argument("--offset", type=int, default=0)
    for name in ("show", "analysis"):
        sub.add_parser(name).add_argument("run_id", type=int)
    for name in ("metrics", "equity"):
        p = sub.add_parser(name)
        p.add_argument("run_id", type=int)
        p.add_argument("--scenario")
        p.add_argument("--segment")
    t = sub.add_parser("trades")
    t.add_argument("run_id", type=int)
    t.add_argument("--scenario")
    t.add_argument("--segment")
    t.add_argument("--rows", type=int, default=100)
    t.add_argument("--offset", type=int, default=0)
    d = sub.add_parser("decisions")
    d.add_argument("run_id", type=int)
    d.add_argument("--symbol")
    d.add_argument("--timeframe")
    d.add_argument("--segment")
    d.add_argument("--rows", type=int, default=100)
    d.add_argument("--offset", type=int, default=0)
    c = sub.add_parser("compare")
    c.add_argument("run_ids", type=int, nargs="+")
    c.add_argument("--scenario", default="base")
    c.add_argument("--segment")
    v = sub.add_parser("verify")
    v.add_argument("run_id", type=int)
    v.add_argument("--replay", action="store_true", help="also re-run the backtest and compare the run hash")
    sub.add_parser("config", help="defaults, cost scenarios and execution model, as GET /backtests/config")
    return ap


def _config(args: argparse.Namespace, settings: Any, now: datetime) -> Any:
    values: dict[str, Any] = {"symbols": args.symbols, "timeframes": args.timeframes, "start": args.start,
                              "end": args.end, "in_sample_end": args.in_sample_end,
                              "validation_end": args.validation_end, "walk_forward_days": args.walk_forward_days,
                              "initial_capital": args.capital, "risk_percent": args.risk_percent,
                              "leverage": args.leverage, "max_concurrent_positions": args.max_positions,
                              "max_portfolio_exposure_percent": args.max_exposure,
                              "instruments": dict(args.instrument) or None,
                              "instrument_source": args.instrument_source or ("command line" if args.instrument
                                                                              else None),
                              "fractional_units": True if args.fractional_units else None,
                              "exit_fractions": args.exit_fractions, "max_holding_bars": args.max_holding,
                              "step_bars": args.step_bars, "macro_mode": args.macro_mode, "ai_mode": args.ai_mode,
                              "signal_overrides": args.signal_overrides, "risk_overrides": args.risk_overrides,
                              "seed": args.seed, "bootstrap_samples": args.bootstrap,
                              "max_decisions": args.max_decisions}
    if args.costs:
        from app.backtesting.config import DEFAULT_SCENARIOS

        values["scenarios"] = {**{k: v.as_dict() for k, v in DEFAULT_SCENARIOS.items()},
                               **{k: {**(DEFAULT_SCENARIOS.get(k, DEFAULT_SCENARIOS["base"]).as_dict()), **v}
                                  for k, v in args.costs.items()}}
    return build(settings, now=now, **values)


def _progress(stream: Any) -> Callable[[int, int], None]:
    last = {"pct": -1}

    def report(n: int, total: int) -> None:
        pct = n * 100 // total
        if pct != last["pct"] and (pct % 5 == 0 or n == total):
            last["pct"] = pct
            print(f"replay {n}/{total} decisions ({pct}%)", file=stream, flush=True)

    return report


def main(argv: list[str] | None = None, *, engine: Any = None,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    if args.cmd == "config":
        print(_dump(config_view()))
        return 0
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    repo = BacktestRepository(engine)
    try:
        if args.cmd == "run":
            from app.backtesting.service import run

            cfg = _config(args, settings, clock())
            try:
                report = run(engine, settings, cfg, clock=clock, dry_run=args.dry_run, progress=_progress(sys.stderr))
            except KeyboardInterrupt:
                print("interrupted: the run is recorded as interrupted; no partial results were stored",
                      file=sys.stderr)
                return 130
            print(_dump(report))
            return 0
        if args.cmd == "list":
            print(_dump(runs_view(repo, status=args.status, limit=args.rows, offset=args.offset)))
            return 0
        if args.cmd == "compare":
            print(_dump(compare_view(repo, args.run_ids, scenario=args.scenario, segment=args.segment)))
            return 0
        if args.run_id < 1:
            raise ParamError("invalid_parameter", "run ids are positive integers")
        if args.cmd == "verify" and args.replay:
            from app.backtesting.service import verify_replay

            r = repo.get(args.run_id)
            if r is None:
                print("no such backtest run", file=sys.stderr)
                return 2
            integrity = verify_view(repo, args.run_id)
            replayed = verify_replay(engine, settings, r, now=clock())
            print(_dump({"integrity": integrity, "replay": replayed}))
            return 0 if integrity["verified"] and replayed["verified"] is not False else 1
        view = {"show": lambda: run_view(repo, args.run_id),
                "analysis": lambda: analysis_view(repo, args.run_id),
                "metrics": lambda: metrics_view(repo, args.run_id, scenario=args.scenario, segment=args.segment),
                "equity": lambda: equity_view(repo, args.run_id, scenario=args.scenario, segment=args.segment),
                "trades": lambda: trades_view(repo, args.run_id, scenario=args.scenario, segment=args.segment,
                                              limit=args.rows, offset=args.offset),
                "decisions": lambda: decisions_view(repo, args.run_id, symbol=args.symbol, timeframe=args.timeframe,
                                                    segment=args.segment, limit=args.rows, offset=args.offset),
                "verify": lambda: verify_view(repo, args.run_id)}[args.cmd]()
        if view is None:
            print("no such backtest run", file=sys.stderr)
            return 2
        print(_dump(view))
        return 1 if args.cmd == "verify" and view["verified"] is False else 0
    except (ParamError, ConfigError, ValueError) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
