"""Scanner CLI (read-only):

    python -m app.scanner universe [--refresh]
    python -m app.scanner run [--max-symbols N] [--timeframes 1h,4h,1d] [--no-fill] [--symbols A,B]
    python -m app.scanner results [--limit 20]
"""

import argparse
import asyncio
import json
import signal
import sys

from app.config import get_settings
from app.core.logging import configure_logging
from app.database import get_engine
from app.scanner.service import create_scanner_service, scan_params


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.scanner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("universe"); u.add_argument("--refresh", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--max-symbols", type=int); r.add_argument("--timeframes"); r.add_argument("--symbols")
    r.add_argument("--no-fill", action="store_true"); r.add_argument("--max-fill-series", type=int)
    res = sub.add_parser("results"); res.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    svc = create_scanner_service(settings, engine)
    if args.cmd == "universe":
        snap = svc.universe.get(refresh=args.refresh)
        print(json.dumps({**snap.summary(), "instruments": [i.symbol for i in snap.eligible]}, indent=2, default=str))
        return 0
    if args.cmd == "results":
        run = svc.runs.latest(svc.exchange, completed_only=True)
        if run is None:
            print("no finished scan", file=sys.stderr)
            return 1
        print(json.dumps({"run_id": run.id, "summary": run.summary,
                          "results": [{k: x.get(k) for k in ("rank", "preliminary_rank", "instrument", "status", "score",
                                                             "exclusion_reasons", "preliminary_reasons")}
                                      | {"conditions": [c["condition"] for c in x.get("conditions", [])]}
                                      for x in (run.results or [])[: args.limit]]}, indent=2, default=str))
        return 0
    overrides = {"max_symbols": args.max_symbols, "max_fill_series": args.max_fill_series,
                 "timeframes": args.timeframes.split(",") if args.timeframes else None,
                 "include_symbols": args.symbols.split(",") if args.symbols else None,
                 "fill_missing": False if args.no_fill else None}
    params = scan_params(settings, **overrides)

    async def go() -> dict:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, svc.request_cancel)
        return await svc.run_to_completion(params, refresh_universe=True)

    out = asyncio.run(go())
    print(json.dumps(out, indent=2, default=str))
    return 0 if out["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
