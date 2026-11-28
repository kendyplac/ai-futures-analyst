"""Derivatives CLI (Stage 7.1: funding). One-shot commands; nothing runs in the background.

    python -m app.derivatives funding-current [--symbols A,B]
    python -m app.derivatives funding-history --symbols A,B (--days N | --start ISO --end ISO)
    python -m app.derivatives funding-latest --symbols A,B [--kind settled|estimate] [--days 7] [--rows 5]
    python -m app.derivatives funding-status [--symbols A,B]

``funding-current`` and ``funding-history`` call the OKX public API (no keys) and need
AFA_DERIVATIVES_ENABLED=true; ``funding-latest`` and ``funding-status`` only read the database.
"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import get_settings
from app.core.logging import configure_logging
from app.derivatives.api import exact_json
from app.derivatives.funding import CollectorDisabled, FundingCollector, funding_view
from app.derivatives.models import finality_grace
from app.derivatives.repository import DerivativesRepository


def _symbols(text: str | None) -> list[str]:
    return [s.strip().upper() for s in (text or "").split(",") if s.strip()]


def _iso(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamps need a timezone, e.g. 2026-11-01T00:00:00Z")
    return value.astimezone(UTC)


def _dump(obj: Any) -> str:
    def plain(x: Any) -> Any:
        if is_dataclass(x):
            return {k: plain(v) for k, v in asdict(x).items()}
        if isinstance(x, list):
            return [plain(v) for v in x]
        if isinstance(x, dict):
            return {k: plain(v) for k, v in x.items()}
        return x

    return json.dumps(exact_json(plain(obj)), indent=2)


def main(argv: list[str] | None = None, *, engine: Any = None,
         adapter_factory: Callable[[Any], Any] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.derivatives")
    sub = ap.add_subparsers(dest="cmd", required=True)
    cur = sub.add_parser("funding-current", help="store the current funding view (estimates)")
    cur.add_argument("--symbols", help="comma-separated; default: most liquid up to AFA_DERIVATIVES_MAX_SYMBOLS")
    hist = sub.add_parser("funding-history", help="store settled funding for a time range")
    hist.add_argument("--symbols", required=True)
    rng = hist.add_mutually_exclusive_group(required=True)
    rng.add_argument("--days", type=int)
    rng.add_argument("--start", type=_iso)
    hist.add_argument("--end", type=_iso)
    lat = sub.add_parser("funding-latest", help="show stored funding (database only)")
    lat.add_argument("--symbols", required=True)
    lat.add_argument("--kind", choices=["settled", "estimate"], default="settled")
    lat.add_argument("--days", type=int, default=7)
    lat.add_argument("--rows", type=int, default=5)
    st = sub.add_parser("funding-status", help="collector configuration and data freshness (database only)")
    st.add_argument("--symbols")
    args = ap.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level)
    if engine is None:
        from app.database import get_engine

        engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    repo = DerivativesRepository(engine, batch_size=settings.derivatives_batch_size)
    now = datetime.now(UTC)

    if args.cmd in ("funding-current", "funding-history"):
        if adapter_factory is None:
            from app.market_data.exchange import create_adapter

            adapter_factory = lambda s: create_adapter(s, s.derivatives_exchange)  # noqa: E731
        adapter = adapter_factory(settings)
        try:
            collector = FundingCollector(settings, repo, adapter)
            if args.cmd == "funding-current":
                report = collector.collect_current(_symbols(args.symbols) or None)
                ok = report.error is None and report.stopped is None
            else:
                if args.days is not None:
                    if args.days < 1:
                        print("--days must be >= 1", file=sys.stderr)
                        return 2
                    start, end = now - timedelta(days=args.days), now
                else:
                    start, end = args.start, args.end or now
                report = collector.backfill(_symbols(args.symbols), start, end)
                ok = all(r.error is None and r.stopped is None for r in report)
        except CollectorDisabled as exc:
            print(f"{exc}. Set AFA_DERIVATIVES_ENABLED=true to collect (public data only, no keys).", file=sys.stderr)
            return 3
        except ValueError as exc:
            print(f"invalid request: {exc}", file=sys.stderr)
            return 2
        finally:
            close = getattr(adapter, "close", None)
            if callable(close):
                close()
        print(_dump(report))
        return 0 if ok else 1

    if args.cmd == "funding-latest":
        out = []
        for symbol in _symbols(args.symbols):
            view = funding_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol, kind=args.kind,
                                as_of=now, start=now - timedelta(days=args.days), limit=max(1, args.rows))
            out.append(view)
        print(_dump(out))
        return 0

    status: dict[str, Any] = {
        "enabled": settings.derivatives_enabled, "exchange": settings.derivatives_exchange,
        "scheduled_collection": False,  # Stage 7.1: manual one-shot commands only
        "max_symbols": settings.derivatives_max_symbols,
        "request_budget_per_cycle": settings.derivatives_request_budget_per_cycle,
        "backfill_max_requests": settings.derivatives_backfill_max_requests,
        "history_max_days": settings.derivatives_history_max_days,
        "job_timeout_seconds": settings.derivatives_job_timeout_seconds,
        "settled_available_after_seconds": int(finality_grace(settings).total_seconds()),
        "freshness_funding_seconds": settings.derivatives_freshness_funding_seconds,
        "instruments": [],
    }
    for symbol in _symbols(args.symbols):
        entry = {"symbol": symbol}
        for kind in ("estimate", "settled"):
            view = funding_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol, kind=kind,
                                as_of=now, start=now - timedelta(days=settings.derivatives_history_max_days), limit=1)
            entry[kind] = {"freshness": view["freshness"], "stored_rows_in_window": view["summary"]["count"]}
        status["instruments"].append(entry)
    print(_dump(status))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
