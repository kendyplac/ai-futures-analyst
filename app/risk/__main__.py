"""Risk CLI (Stage 12.5). One-shot commands; nothing is scheduled, nothing is traded, no order is placed.

    python -m app.risk assess SIGNAL_ID [SIGNAL_ID ...] [--as-of ISO] [--dry-run]
                          [--equity USDT --risk-percent P [--leverage L] [--open-risk-percent P]]
                          [--contract-value C --lot-size S [--min-size M]] [--tick-size T] [--instrument-max-leverage X]
    python -m app.risk latest [--symbols A,B] [--timeframe 5m] [--as-of ISO]
    python -m app.risk history --symbol BTC-USDT-SWAP [--timeframe 1H] [--start ISO] [--end ISO]
                               [--decision APPROVED,REDUCED,REJECTED,NO_TRADE] [--rows 100] [--offset 0] [--as-of ISO]
    python -m app.risk for-signal SIGNAL_ID [--as-of ISO]
    python -m app.risk show ID [--as-of ISO]
    python -m app.risk explain ID [--as-of ISO]
    python -m app.risk verify ID [--as-of ISO]
    python -m app.risk rules [--timeframe 5m]

``assess`` reads the stored signal and the stored market data (no network) at one ``as_of`` (default now; the signal
must already exist then), runs the risk engine and stores the assessment (``--dry-run``: only prints it). A position
size is computed ONLY from account inputs given here (``--equity`` and ``--risk-percent``; the risk % and leverage may
also come from AFA_RISK_ACCOUNT_RISK_PERCENT / AFA_RISK_ACCOUNT_LEVERAGE). Supplied account and instrument inputs are
stored with the assessment (needed to verify it); use ``--dry-run`` to keep them out of the database. All other
commands only read and print the same JSON as the matching ``GET /risk/...`` route. Exit codes: 0 ok (REJECTED and
NO_TRADE are results, not errors); 1 a verification failed; 2 invalid arguments, an unknown signal / assessment or no
database.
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
from app.risk.inputs import InputError, account_inputs, instrument_inputs
from app.risk.repository import QueryTooLarge, RiskRepository
from app.risk.service import InvalidRequest, assess
from app.risk.views import (
    ParamError,
    assessment_view,
    explanation_view,
    history_view,
    latest_view,
    parse_decisions,
    rules_view,
    signal_assessments_view,
    verify_view,
)
from app.signals.rules import TIMEFRAMES, normalize_timeframe
from app.signals.service import InvalidRequest as SignalRequestError
from app.signals.service import check_timeframe, parse_symbols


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
    ap = argparse.ArgumentParser(prog="python -m app.risk")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assess", help="assess stored signals at one as_of and store the assessments")
    a.add_argument("signal_ids", type=int, nargs="+")
    a.add_argument("--as-of", type=_iso, help="default now; never in the future; the signal must exist then")
    a.add_argument("--dry-run", action="store_true", help="print the assessments with their inputs; store nothing")
    acct = a.add_argument_group("account inputs (optional; a position size needs equity and risk percent)")
    acct.add_argument("--equity", help="account equity in USDT")
    acct.add_argument("--risk-percent", help="risk per trade in %% of equity (at most AFA_RISK_MAX_RISK_PERCENT)")
    acct.add_argument("--leverage", help="the leverage you intend to set (caps the notional; gives a margin estimate)")
    acct.add_argument("--open-risk-percent", help="risk already open in other positions, %% of equity")
    inst = a.add_argument_group("instrument specification (optional; from the exchange's instrument list)")
    inst.add_argument("--contract-value", help="base-asset units per contract (OKX ctVal x ctMult)")
    inst.add_argument("--lot-size", help="contract increment (OKX lotSz)")
    inst.add_argument("--min-size", help="minimum contracts (OKX minSz)")
    inst.add_argument("--tick-size", help="price increment (OKX tickSz)")
    inst.add_argument("--instrument-max-leverage", help="the instrument's maximum leverage (OKX lever)")
    lt = sub.add_parser("latest", help="newest assessment per instrument, as GET /risk/assessments/latest")
    lt.add_argument("--symbols")
    lt.add_argument("--timeframe", type=_timeframe)
    lt.add_argument("--as-of", type=_iso)
    h = sub.add_parser("history", help="assessments of one instrument, as GET /risk/assessments/history")
    h.add_argument("--symbol", required=True)
    h.add_argument("--timeframe", type=_timeframe)
    h.add_argument("--start", type=_iso)
    h.add_argument("--end", type=_iso)
    h.add_argument("--decision")
    h.add_argument("--rows", type=int, default=100)
    h.add_argument("--offset", type=int, default=0)
    h.add_argument("--as-of", type=_iso)
    fs = sub.add_parser("for-signal", help="assessments of one signal, as GET /risk/signals/{signal_id}")
    fs.add_argument("signal_id", type=int)
    fs.add_argument("--as-of", type=_iso)
    for name, help_text in (("show", "one assessment with inputs, as GET /risk/assessments/{id}"),
                            ("explain", "how stop, targets and size were derived, as GET /risk/assessments/{id}/explanation"),
                            ("verify", "re-compute from the stored inputs, as GET /risk/assessments/{id}/verify")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("assessment_id", type=int)
        p.add_argument("--as-of", type=_iso)
    ru = sub.add_parser("rules", help="current risk rules and parameters, as GET /risk/rules")
    ru.add_argument("--timeframe", type=_timeframe, help="pick out one timeframe's parameters")
    return ap


def _account(args: argparse.Namespace, settings: Any) -> dict[str, Any] | None:
    """Account inputs from the flags; the risk % / leverage preferences from the configuration only with --equity."""
    sources = {}
    risk_percent, leverage = args.risk_percent, args.leverage
    if args.equity is not None:
        sources["equity"] = "command line"
        if risk_percent is None and settings.risk_account_risk_percent is not None:
            risk_percent, sources["risk_percent"] = settings.risk_account_risk_percent, "AFA_RISK_ACCOUNT_RISK_PERCENT"
        if leverage is None and settings.risk_account_leverage is not None:
            leverage, sources["leverage"] = settings.risk_account_leverage, "AFA_RISK_ACCOUNT_LEVERAGE"
    account = account_inputs(equity=args.equity, risk_percent=risk_percent, leverage=leverage,
                             open_risk_percent=args.open_risk_percent)
    if account is None:
        return None
    for key in ("risk_percent", "leverage", "open_risk_percent"):
        if account.get(key) is not None:
            sources.setdefault(key, "command line")
    return {**account, "sources": sources}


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
    repo = RiskRepository(engine)
    now = clock()
    try:
        if args.cmd == "assess":
            instrument = instrument_inputs(contract_value=args.contract_value, lot_size=args.lot_size,
                                           min_size=args.min_size, tick_size=args.tick_size,
                                           max_leverage=args.instrument_max_leverage)
            report = assess(engine, settings, signal_ids=args.signal_ids, as_of=args.as_of,
                            account=_account(args, settings), instrument=instrument, clock=clock,
                            dry_run=args.dry_run)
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
                raise ParamError("invalid_symbol", "give exactly one symbol")
            print(_dump(history_view(repo, settings, as_of=as_of, symbol=symbol[0],
                                     timeframe=check_timeframe(args.timeframe) if args.timeframe else None,
                                     start=args.start, end=args.end, decisions=parse_decisions(args.decision),
                                     limit=args.rows, offset=args.offset)))
            return 0
        if args.cmd == "for-signal":
            if args.signal_id < 1:
                raise ParamError("invalid_parameter", "the signal id must be a positive integer")
            print(_dump(signal_assessments_view(repo, args.signal_id, as_of=as_of)))
            return 0
        build = {"show": assessment_view, "explain": explanation_view, "verify": verify_view}[args.cmd]
        view = build(repo, args.assessment_id, as_of=as_of) if args.assessment_id >= 1 else None
        if view is None:
            print("no such risk assessment known at as_of", file=sys.stderr)
            return 2
        print(_dump(view))
        return 1 if args.cmd == "verify" and view["verified"] is False else 0
    except (ParamError, InvalidRequest, SignalRequestError, InputError, QueryTooLarge) as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
