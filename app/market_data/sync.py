"""Command-line entry point: ``python -m app.market_data.sync``.

Downloads/updates historical candles into the configured database and prints a
JSON report. Exit code 0 only if every series synced without error.
"""

import argparse
import json
import sys
from dataclasses import asdict

from app.config import get_settings
from app.core.logging import configure_logging
from app.database import get_engine
from app.market_data.exchange import create_adapter
from app.market_data.repository import CandleRepository
from app.market_data.service import MarketDataService, SeriesSyncReport
from app.market_data.timeframes import Timeframe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync historical candles into the database.")
    parser.add_argument(
        "--exchange",
        choices=["binance_usdm", "okx"],
        help="default: AFA_MARKET_EXCHANGE",
    )
    parser.add_argument("--symbols", help="comma-separated; default: the exchange's configured list")
    parser.add_argument("--timeframes", help="comma-separated; default: AFA_MARKET_TIMEFRAMES")
    parser.add_argument("--lookback-days", type=int, help="override lookback for all timeframes")
    parser.add_argument("--include-provisional", action="store_true")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level)
    engine = get_engine()
    if engine is None:
        print(json.dumps({"error": "AFA_DATABASE_URL is not set"}), file=sys.stderr)
        return 2

    exchange = args.exchange or settings.market_exchange
    symbols = args.symbols.split(",") if args.symbols else settings.symbols_for(exchange)
    names = args.timeframes.split(",") if args.timeframes else settings.market_timeframes
    timeframes = [Timeframe(n.strip()) for n in names]
    lookback = dict(settings.history_lookback_days)
    if args.lookback_days:
        lookback = dict.fromkeys(lookback, args.lookback_days)

    adapter = create_adapter(settings, exchange)
    try:
        service = MarketDataService(
            adapter, CandleRepository(engine), page_size=settings.klines_page_size
        )

        def progress(done: int, total: int, series: SeriesSyncReport) -> None:
            print(f"[{done}/{total}] {series.symbol} {series.timeframe} ok={series.ok}", file=sys.stderr)

        report = service.sync_all(
            [s.strip().upper() for s in symbols],
            timeframes,
            lookback,
            include_provisional=args.include_provisional,
            progress=progress,
        )
    finally:
        adapter.close()

    print(json.dumps({**asdict(report), "ok": report.ok}, indent=2, default=str))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
