"""Standalone stream process.

    python -m app.market_data.stream run      # run until SIGINT/SIGTERM
    python -m app.market_data.stream status   # print health JSON (reads the DB snapshot)
    python -m app.market_data.stream latest [--symbol BTC-USDT-SWAP]

Run exactly one ``run`` process per exchange (a second one waits in standby).
"""

import argparse
import asyncio
import json
import logging
import signal
import sys

from app.config import get_settings
from app.core.logging import configure_logging
from app.database import get_engine
from app.market_data.stream.service import create_stream_service
from app.market_data.stream.view import stream_latest, stream_status


async def _run() -> int:
    settings = get_settings()
    engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set; the stream stores candles in PostgreSQL.", file=sys.stderr)
        return 2
    service = create_stream_service(settings, engine)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, service.request_stop)
    try:
        await service.run()
    finally:
        service.close()
    return 1 if service.fatal_error else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.market_data.stream")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("run")
    sub.add_parser("status")
    latest = sub.add_parser("latest")
    latest.add_argument("--symbol")
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    cmd = args.cmd or "run"
    if cmd == "run":
        if not settings.stream_enabled:
            logging.getLogger(__name__).warning("AFA_STREAM_ENABLED is false; running anyway because it was requested explicitly")
        return asyncio.run(_run())
    engine = get_engine()
    if engine is None:
        print("AFA_DATABASE_URL is not set.", file=sys.stderr)
        return 2
    if cmd == "status":
        print(json.dumps(stream_status(engine, settings, "okx"), indent=2, default=str))
    else:
        print(json.dumps(stream_latest(engine, settings, "okx", args.symbol), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
