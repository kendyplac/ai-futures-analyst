"""Derivatives CLI (Stage 7.1 funding, 7.2 open interest, 7.3 long/short, 7.4 liquidations, 7.5 overview).
One-shot commands; nothing runs in the background (``liquidations-start`` runs in the foreground until stopped).

    python -m app.derivatives funding-current [--symbols A,B]
    python -m app.derivatives funding-history --symbols A,B (--days N | --start ISO --end ISO)
    python -m app.derivatives funding-latest --symbols A,B [--kind settled|estimate] [--days 7] [--rows 5]
    python -m app.derivatives funding-status [--symbols A,B]

    python -m app.derivatives oi-current [--symbols A,B]
    python -m app.derivatives oi-backfill --symbols A,B --period 1H (--days N | --start ISO --end ISO)
    python -m app.derivatives oi-latest --symbols A,B [--timeframe snapshot|1H|...]
    python -m app.derivatives oi-history --symbols A,B [--timeframe 1H] [--days 7] [--rows 20] [--units contracts,coin,usd]
    python -m app.derivatives oi-analytics --symbols A,B [--timeframe 1H] [--days 7] [--units ...] [--zscore 3]
    python -m app.derivatives oi-status [--symbols A,B]

    python -m app.derivatives ls-current [--symbols A,B] [--currencies BTC,ETH] [--datasets ...] [--period 5m]
    python -m app.derivatives ls-backfill (--symbols A,B | --currencies BTC) --period 1H [--datasets ...] (--days N | --start ISO [--end ISO])
    python -m app.derivatives ls-latest --symbols A,B [--dataset accounts|top_accounts|top_positions|currency_accounts] [--timeframe 1H]
    python -m app.derivatives ls-history --symbols A,B [--dataset ...] [--timeframe 1H] [--days 7] [--rows 20]
    python -m app.derivatives ls-analytics --symbols A,B [--dataset ...] [--timeframe 1H] [--days 7] [--zscore 3]
    python -m app.derivatives ls-status [--symbols A,B] [--currencies BTC] [--timeframes 5m,1H,1D]

    python -m app.derivatives liquidations-start [--symbols A,B] [--duration SECONDS]   # foreground; Ctrl+C stops
    python -m app.derivatives liquidations-latest --symbols A,B [--rows 10]
    python -m app.derivatives liquidations-history --symbols A,B [--hours 24] [--rows 50] [--side long|short]
    python -m app.derivatives liquidations-analytics --symbols A,B [--hours 24] [--bucket 3600]
    python -m app.derivatives liquidations-status [--hours 24]

    python -m app.derivatives overview --symbols A,B [--timeframe 1H] [--as-of ISO] [--unit coin]
                                       [--long-short-dataset accounts] [--funding-kind settled]

``funding-current``, ``funding-history``, ``oi-current``, ``oi-backfill``, ``ls-current``,
``ls-backfill`` and ``liquidations-start`` call the OKX public API / WebSocket (no keys) and need
AFA_DERIVATIVES_ENABLED=true; all other commands only read the database. For ``currency_accounts``
the symbol is a currency (e.g. BTC). There is no liquidation backfill: OKX documents no history.
``overview`` prints, for each symbol and ONE shared as_of, the same JSON as
``GET /derivatives/overview/okx/{symbol}`` with the same parameters (``horizon_views.overview_view``).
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
from app.derivatives.api import exact_json, oi_series, parse_units
from app.derivatives.funding import CollectorDisabled, FundingCollector, funding_view
from app.derivatives.long_short import DATASETS as LS_DATASETS
from app.derivatives.long_short import INSTRUMENT_DATASETS, LongShortCollector, dataset_periods, long_short_view
from app.derivatives.models import finality_grace
from app.derivatives.open_interest import OpenInterestCollector, open_interest_view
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
         adapter_factory: Callable[[Any], Any] | None = None, ws_connect: Any = None) -> int:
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
    oic = sub.add_parser("oi-current", help="store the current open interest (snapshots)")
    oic.add_argument("--symbols", help="comma-separated; default: most liquid up to AFA_DERIVATIVES_MAX_SYMBOLS")
    oib = sub.add_parser("oi-backfill", help="store open-interest bars of one period for a time range")
    oib.add_argument("--symbols", required=True)
    oib.add_argument("--period", required=True, help="OKX bar size, e.g. 5m, 1H, 4H, 1D (UTC+8), 1Dutc")
    oirng = oib.add_mutually_exclusive_group(required=True)
    oirng.add_argument("--days", type=int)
    oirng.add_argument("--start", type=_iso)
    oib.add_argument("--end", type=_iso)
    for name, help_text in (("oi-latest", "latest stored open interest"), ("oi-history", "stored open-interest rows"),
                            ("oi-analytics", "open-interest analytics")):
        p = sub.add_parser(name, help=f"{help_text} (database only)")
        p.add_argument("--symbols", required=True)
        p.add_argument("--timeframe", default="snapshot" if name == "oi-latest" else "1H")
        p.add_argument("--days", type=int, default=7)
        p.add_argument("--rows", type=int, default=20)
        p.add_argument("--units", default="contracts,coin,usd")
        p.add_argument("--zscore", type=float, default=3.0)
    ois = sub.add_parser("oi-status", help="open-interest data freshness (database only)")
    ois.add_argument("--symbols")
    ois.add_argument("--timeframes", default="snapshot,1H,1D")
    lsc = sub.add_parser("ls-current", help="store the newest long/short bars (latest closed + open)")
    lsc.add_argument("--symbols", help="instrument ids; default: AFA_DERIVATIVES_LONG_SHORT_SYMBOLS or most liquid")
    lsc.add_argument("--currencies", help="currencies for currency_accounts; default: base coins of the symbols")
    lsc.add_argument("--datasets", default=",".join(LS_DATASETS))
    lsc.add_argument("--period", default="5m")
    lsb = sub.add_parser("ls-backfill", help="store long/short bars of one period for a time range")
    lsb.add_argument("--symbols")
    lsb.add_argument("--currencies")
    lsb.add_argument("--datasets", default=",".join(LS_DATASETS))
    lsb.add_argument("--period", required=True, help="e.g. 5m, 1H, 4H, 1D (UTC+8), 1Dutc; currency: 5m/1H/1D")
    lsrng = lsb.add_mutually_exclusive_group(required=True)
    lsrng.add_argument("--days", type=int)
    lsrng.add_argument("--start", type=_iso)
    lsb.add_argument("--end", type=_iso)
    for name, help_text in (("ls-latest", "latest stored long/short ratio"), ("ls-history", "stored long/short rows"),
                            ("ls-analytics", "long/short analytics")):
        p = sub.add_parser(name, help=f"{help_text} (database only)")
        p.add_argument("--symbols", required=True, help="instrument ids, or currencies for currency_accounts")
        p.add_argument("--dataset", choices=list(LS_DATASETS), default="accounts")
        p.add_argument("--timeframe", default="1H")
        p.add_argument("--days", type=int, default=7)
        p.add_argument("--rows", type=int, default=20)
        p.add_argument("--zscore", type=float, default=3.0)
    lss = sub.add_parser("ls-status", help="long/short data freshness (database only)")
    lss.add_argument("--symbols")
    lss.add_argument("--currencies")
    lss.add_argument("--timeframes", default="5m,1H,1D")
    lqs = sub.add_parser("liquidations-start", help="collect the OKX liquidation stream (foreground, until stopped)")
    lqs.add_argument("--symbols", help="only these instruments; default: all active USDT-margined crypto perpetuals")
    lqs.add_argument("--duration", type=float, help="stop after this many seconds (default: until Ctrl+C / SIGTERM)")
    for name, help_text in (("liquidations-latest", "latest stored liquidations"),
                            ("liquidations-history", "stored liquidations of a window"),
                            ("liquidations-analytics", "liquidation analytics and coverage")):
        p = sub.add_parser(name, help=f"{help_text} (database only)")
        p.add_argument("--symbols", required=True)
        p.add_argument("--hours", type=int, default=24)
        p.add_argument("--rows", type=int, default=10 if name == "liquidations-latest" else 50)
        p.add_argument("--side", choices=["long", "short"])
        p.add_argument("--bucket", type=int, default=3600, help="bucket seconds for analytics")
    lqst = sub.add_parser("liquidations-status", help="stream coverage, freshness and events per instrument (database only)")
    lqst.add_argument("--hours", type=int, default=24)
    ov = sub.add_parser("overview", help="analytics overview at one as_of, as GET /derivatives/overview (database only)")
    ov.add_argument("--symbols", required=True, help="OKX USDT perpetuals, e.g. BTC-USDT-SWAP,ETH-USDT-SWAP")
    ov.add_argument("--timeframe", default="1H", help="OKX bar size shared by open interest, price + OI and long/short")
    ov.add_argument("--as-of", type=_iso, help="ISO time with timezone; default now; never in the future")
    ov.add_argument("--unit", choices=["contracts", "coin", "usd"], default="coin")
    ov.add_argument("--long-short-dataset", choices=["accounts", "top_accounts", "top_positions"], default="accounts")
    ov.add_argument("--funding-kind", choices=["settled", "estimate"], default="settled")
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

    if args.cmd.startswith("oi-"):
        return _open_interest(args, settings, repo, now, adapter_factory)
    if args.cmd.startswith("ls-"):
        return _long_short(args, settings, repo, now, adapter_factory)
    if args.cmd.startswith("liquidations-"):
        return _liquidations(args, settings, repo, engine, now, adapter_factory, ws_connect)
    if args.cmd == "overview":
        return _overview(args, settings, repo, engine, now)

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


def _open_interest(args: argparse.Namespace, settings: Any, repo: DerivativesRepository, now: datetime,
                   adapter_factory: Callable[[Any], Any] | None) -> int:
    if args.cmd in ("oi-current", "oi-backfill"):
        if adapter_factory is None:
            from app.market_data.exchange import create_adapter

            adapter_factory = lambda s: create_adapter(s, s.derivatives_exchange)  # noqa: E731
        adapter = adapter_factory(settings)
        try:
            collector = OpenInterestCollector(settings, repo, adapter)
            if args.cmd == "oi-current":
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
                report = collector.backfill(_symbols(args.symbols), args.period, start, end)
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

    if args.cmd == "oi-status":
        out: dict[str, Any] = {"enabled": settings.derivatives_enabled, "scheduled_collection": False,
                               "freshness_open_interest_seconds": settings.derivatives_freshness_open_interest_seconds,
                               "bar_final_after_seconds": int(finality_grace(settings).total_seconds()),
                               "instruments": []}
        try:
            timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]
            series = {t: oi_series(t) for t in timeframes}
        except ValueError as exc:
            print(f"invalid request: {exc}", file=sys.stderr)
            return 2
        for symbol in _symbols(args.symbols):
            entry: dict[str, Any] = {"symbol": symbol}
            for t, (source, seconds) in series.items():
                view = open_interest_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol,
                                          source=source, period_seconds=seconds, as_of=now,
                                          start=now - timedelta(days=settings.derivatives_history_max_days), limit=1)
                entry[t] = {"freshness": view["freshness"], "stored_rows_in_window": view["analytics"]["count"]}
            out["instruments"].append(entry)
        print(_dump(out))
        return 0

    try:
        source, seconds = oi_series(args.timeframe)
        units = parse_units(args.units)
    except ValueError as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return 2
    if args.days < 1 or args.rows < 1:
        print("--days and --rows must be >= 1", file=sys.stderr)
        return 2
    out_list = []
    for symbol in _symbols(args.symbols):
        view = open_interest_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol, source=source,
                                  period_seconds=seconds, as_of=now, start=now - timedelta(days=args.days),
                                  limit=args.rows, units=units, zscore=args.zscore)
        if args.cmd == "oi-latest":
            view = {k: view[k] for k in ("symbol", "source", "period_seconds", "as_of", "freshness", "meaning")} | {
                "latest": view["rows"][-1] if view["rows"] else None}
        elif args.cmd == "oi-history":
            view.pop("analytics")
        else:
            view.pop("rows")
        out_list.append(view)
    print(_dump(out_list))
    return 0


def _long_short(args: argparse.Namespace, settings: Any, repo: DerivativesRepository, now: datetime,
                adapter_factory: Callable[[Any], Any] | None) -> int:
    if args.cmd in ("ls-current", "ls-backfill"):
        if adapter_factory is None:
            from app.market_data.exchange import create_adapter

            adapter_factory = lambda s: create_adapter(s, s.derivatives_exchange)  # noqa: E731
        adapter = adapter_factory(settings)
        try:
            collector = LongShortCollector(settings, repo, adapter)
            datasets = args.datasets.split(",")
            if args.cmd == "ls-current":
                report = collector.collect_current(_symbols(args.symbols) or None, datasets, args.period,
                                                   _symbols(args.currencies))
            else:
                if args.days is not None:
                    if args.days < 1:
                        print("--days must be >= 1", file=sys.stderr)
                        return 2
                    start, end = now - timedelta(days=args.days), now
                else:
                    start, end = args.start, args.end or now
                report = collector.backfill(_symbols(args.symbols), datasets, args.period, start, end,
                                            _symbols(args.currencies))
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
        ok = report.error is None and report.stopped is None and all(
            r.error is None and r.stopped is None for r in report.series)
        return 0 if ok else 1

    if args.cmd == "ls-status":
        timeframes = [t.strip() for t in args.timeframes.split(",") if t.strip()]
        known = set(dataset_periods("accounts")) | set(dataset_periods("currency_accounts"))
        if not timeframes or any(t not in known for t in timeframes):
            print(f"invalid request: timeframes must be OKX bar sizes, e.g. 5m,1H,1D; got {args.timeframes!r}",
                  file=sys.stderr)
            return 2
        out: dict[str, Any] = {"enabled": settings.derivatives_enabled, "scheduled_collection": False,
                               "freshness_long_short_seconds": settings.derivatives_freshness_long_short_seconds,
                               "bar_final_after_seconds": int(finality_grace(settings).total_seconds()),
                               "series": []}
        targets = [(s, d) for s in _symbols(args.symbols) for d in INSTRUMENT_DATASETS]
        targets += [(c, "currency_accounts") for c in _symbols(args.currencies)]
        for symbol, dataset in targets:
            entry: dict[str, Any] = {"symbol": symbol, "dataset": dataset}
            for t in timeframes:
                if t not in dataset_periods(dataset):
                    entry[t] = {"freshness": {"status": "UNSUPPORTED"}, "stored_rows_in_window": 0}
                    continue
                view = long_short_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol,
                                       dataset=dataset, period=t, as_of=now,
                                       start=now - timedelta(days=settings.derivatives_history_max_days), limit=1)
                entry[t] = {"freshness": view["freshness"], "stored_rows_in_window": view["analytics"]["count"]}
            out["series"].append(entry)
        print(_dump(out))
        return 0

    if args.days < 1 or args.rows < 1:
        print("--days and --rows must be >= 1", file=sys.stderr)
        return 2
    out_list = []
    for symbol in _symbols(args.symbols):
        try:
            view = long_short_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol,
                                   dataset=args.dataset, period=args.timeframe, as_of=now,
                                   start=now - timedelta(days=args.days), limit=args.rows, zscore=args.zscore)
        except ValueError as exc:
            print(f"invalid request: {exc}", file=sys.stderr)
            return 2
        if args.cmd == "ls-latest":
            view = {k: view[k] for k in ("symbol", "dataset", "scope", "metric", "measures", "source", "period",
                                         "as_of", "freshness", "meaning")} | {
                "latest": view["rows"][-1] if view["rows"] else None,
                "latest_calculated_shares": view["analytics"].get("latest_calculated_shares")}
        elif args.cmd == "ls-history":
            view.pop("analytics")
        else:
            view.pop("rows")
        out_list.append(view)
    print(_dump(out_list))
    return 0


def _liquidations(args: argparse.Namespace, settings: Any, repo: DerivativesRepository, engine: Any, now: datetime,
                  adapter_factory: Callable[[Any], Any] | None, ws_connect: Any) -> int:
    from app.derivatives.liquidations import LiquidationCollector, instrument_counts, liquidation_view, stream_health
    from app.derivatives.liquidations_analytics import LIMITATIONS

    if args.cmd == "liquidations-start":
        return _liquidations_start(args, settings, repo, engine, adapter_factory, ws_connect, LiquidationCollector)
    if args.hours < 1 or args.hours > 720:
        print("--hours must be 1..720", file=sys.stderr)
        return 2
    start = now - timedelta(hours=args.hours)
    if args.cmd == "liquidations-status":
        health, _ = stream_health(repo, settings, exchange=settings.derivatives_exchange, as_of=now, start=start, end=now)
        out = {"enabled": settings.derivatives_enabled, "scheduled_collection": False, "window_hours": args.hours,
               **health,
               "events_per_instrument": instrument_counts(engine, exchange=settings.derivatives_exchange,
                                                          as_of=now, start=start, end=now),
               "limitations": LIMITATIONS}
        print(_dump(out))
        return 0
    if args.rows < 1:
        print("--rows must be >= 1", file=sys.stderr)
        return 2
    out_list = []
    for symbol in _symbols(args.symbols):
        try:
            view = liquidation_view(repo, settings, exchange=settings.derivatives_exchange, symbol=symbol, as_of=now,
                                    start=start, limit=args.rows, bucket_seconds=args.bucket, side=args.side)
        except ValueError as exc:
            print(f"invalid request: {exc}", file=sys.stderr)
            return 2
        if args.cmd == "liquidations-latest":
            view = {k: view[k] for k in ("symbol", "as_of", "freshness", "meaning")} | {
                "events_in_window": view["analytics"]["events"], "latest": view["rows"][::-1]}
        elif args.cmd == "liquidations-history":
            view.pop("analytics")
        else:
            view.pop("rows")
        out_list.append(view)
    print(_dump(out_list))
    return 0


def _liquidations_start(args: argparse.Namespace, settings: Any, repo: DerivativesRepository, engine: Any,
                        adapter_factory: Callable[[Any], Any] | None, ws_connect: Any, collector_cls: Any) -> int:
    import asyncio
    import signal

    from app.market_data.stream.lock import SingleInstanceLock

    if not settings.derivatives_enabled:
        print("derivatives collection is disabled (AFA_DERIVATIVES_ENABLED=false). Set AFA_DERIVATIVES_ENABLED=true "
              "to collect (public data only, no keys).", file=sys.stderr)
        return 3
    if args.duration is not None and args.duration <= 0:
        print("--duration must be > 0", file=sys.stderr)
        return 2
    if adapter_factory is None:
        from app.market_data.exchange import create_adapter

        adapter_factory = lambda s: create_adapter(s, s.derivatives_exchange)  # noqa: E731
    adapter = adapter_factory(settings)
    kwargs: dict[str, Any] = {"symbols": _symbols(args.symbols) or None,
                              "lock": SingleInstanceLock(engine, f"afa-liquidations-{settings.derivatives_exchange}")}
    if ws_connect is not None:
        kwargs["connect"] = ws_connect
    collector = collector_cls(settings, repo, adapter, **kwargs)

    async def go() -> Any:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, collector.request_stop, f"signal({sig.name})")
            except (NotImplementedError, RuntimeError):  # not the main thread (tests) / unsupported platform
                pass
        return await collector.run(duration_seconds=args.duration)

    try:
        report = asyncio.run(go())
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            close()
    print(_dump(report))
    if report.error is not None:
        return 1
    return 0 if report.unsaved == 0 and report.events_unsavable == 0 and not (report.stop_reason or "").startswith(("circuit_open", "database_error",
                                                                                     "subscription_rejected")) else 1


def _overview(args: argparse.Namespace, settings: Any, repo: DerivativesRepository, engine: Any, now: datetime) -> int:
    """Stage 7.5: the overview of each symbol at ONE as_of, validated like the API route; database only."""
    from app.derivatives.api import _USDT_SWAP
    from app.derivatives.horizon_views import overview_view
    from app.market_data.okx import OkxSwapAdapter
    from app.market_data.repository import CandleRepository

    symbols = _symbols(args.symbols)
    bad = [s for s in symbols if not _USDT_SWAP.fullmatch(s)]
    if not symbols or bad:
        print(f"invalid request: symbols must be OKX USDT perpetuals, e.g. BTC-USDT-SWAP; got {bad or args.symbols!r}",
              file=sys.stderr)
        return 2
    if args.timeframe not in OkxSwapAdapter.OI_HISTORY_PERIODS:
        print(f"invalid request: timeframe must be an OKX bar size, one of {list(OkxSwapAdapter.OI_HISTORY_PERIODS)}",
              file=sys.stderr)
        return 2
    as_of = now if args.as_of is None else args.as_of  # _iso: timezone required, normalised to UTC
    if as_of > now:
        print("invalid request: --as-of cannot be in the future", file=sys.stderr)
        return 2
    candles = CandleRepository(engine)
    print(_dump([overview_view(repo, candles, settings, exchange=settings.derivatives_exchange, symbol=symbol,
                               as_of=as_of, timeframe=args.timeframe, unit=args.unit,
                               long_short_dataset=args.long_short_dataset, funding_kind=args.funding_kind)
                 for symbol in symbols]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
