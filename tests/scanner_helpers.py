"""SYNTHETIC exchange and data for scanner tests (no network, source label synthetic_test_fixture)."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.config.settings import Settings
from app.market_data.errors import ExchangeError
from app.market_data.models import ContractInfo, Ticker
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.scanner.service import ScannerService, scan_params
from tests.market_helpers import synthetic_candle  # noqa: F401
from tests.ta_helpers import candles_from_closes, flat_closes, trend_closes
from tests.test_okx_integration import BackwardFake

NOW = datetime(2026, 3, 10, 12, 30, tzinfo=UTC)
H1, H4 = Timeframe.H1, Timeframe.H4


def c(symbol, **over):
    base = symbol.split("-")[0]
    fields = dict(symbol=symbol, base_asset=base, quote_asset="USDT", contract_type="PERPETUAL",
                  status="TRADING", asset_class="crypto")
    fields.update(over)
    return ContractInfo(**fields)


INVALID_CONTRACTS = [
    c("AAPL-USDT-SWAP", asset_class="equity"),
    c("XAU-USDT-SWAP", asset_class="commodity"),
    c("BTC-USD-SWAP", quote_asset="USD"),
    c("OLD-USDT-SWAP", status="suspend/normal"),
    c("BTC-USDT-260327", contract_type="OTHER"),  # dated future
    c("bad_symbol", base_asset="BAD"),
    c("GGG-USDT-SWAP", base_asset="HHH"),
    c("EMPTY-USDT-SWAP", base_asset=""),
]


class ScanAdapter(BackwardFake):
    """Fake OKX: contracts, batched tickers, synthetic REST candles; failures can be injected."""

    def __init__(self, contracts, *, now=NOW, tickers=None, candle_error=None, ticker_error=None, **kw):
        super().__init__(contracts, now=now, **kw)
        self.tickers = tickers or {}
        self.candle_error = candle_error  # ExchangeError raised by fetch_candles
        self.ticker_error = ticker_error
        self.list_calls = self.ticker_calls = 0

    def list_contracts(self):
        self.list_calls += 1
        return super().list_contracts()

    def fetch_tickers(self):
        self.ticker_calls += 1
        if self.ticker_error:
            raise self.ticker_error
        return {s: Ticker("okx", s, Decimal(str(px)), Decimal(str(vol)), self.now, "synthetic_test_fixture")
                for s, (px, vol) in self.tickers.items()}

    def fetch_candles(self, symbol, timeframe, **kw):
        if isinstance(self.candle_error, ExchangeError):
            raise self.candle_error
        return super().fetch_candles(symbol, timeframe, **kw)


def seed(engine, symbol, closes, tf=H1, *, end=NOW, volumes=None):
    """Store closed synthetic candles whose last candle closes just before ``end``."""
    start = tf.floor(end) - tf.delta * len(closes)
    cs = candles_from_closes(closes, tf, start=start, symbol=symbol, volumes=volumes)
    CandleRepository(engine).save_candles([c for c in cs if c.close_time < end])
    return cs


def make_settings(**kw):
    base = dict(scanner_timeframes=["1h", "4h"], scanner_primary_timeframe="1h", scanner_min_run_interval_seconds=0,
                scanner_max_concurrency=3, scanner_fill_missing=False, scanner_min_candles=200)
    base.update(kw)
    return Settings(_env_file=None, **base)


def make_service(engine, adapter, **settings_kw):
    s = make_settings(**settings_kw)
    return ScannerService(settings=s, engine=engine, adapter=adapter, clock=lambda: NOW), s


def run_scan(svc, settings, **overrides):
    return asyncio.run(svc.run_to_completion(scan_params(settings, **overrides)))


__all__ = ["flat_closes", "trend_closes", "timedelta"]
