"""Helpers that build SYNTHETIC candles and a fake exchange for tests.

Nothing here is real market data. Source label: ``synthetic_test_fixture``.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.market_data.errors import ExchangeError
from app.market_data.exchange import ExchangeAdapter
from app.market_data.models import Candle, ConnectivityReport, ContractInfo
from app.market_data.timeframes import Timeframe, from_millis, to_millis

NOW = datetime(2026, 1, 15, 12, 7, 30, tzinfo=UTC)
FAKE_EXCHANGE = "fake_test_exchange"
FAKE_SOURCE = "synthetic_test_fixture"


def synthetic_candle(
    symbol: str,
    tf: Timeframe,
    open_time: datetime,
    *,
    now: datetime = NOW,
    exchange: str = FAKE_EXCHANGE,
) -> Candle:
    close_time = open_time + tf.delta - timedelta(milliseconds=1)
    base = Decimal(100 + (to_millis(open_time) // tf.milliseconds) % 50)
    return Candle(
        exchange=exchange,
        symbol=symbol,
        timeframe=tf,
        open_time=open_time,
        close_time=close_time,
        open=base,
        high=base + 2,
        low=base - 2,
        close=base + 1,
        volume=Decimal("10.5"),
        quote_volume=Decimal("1050.25"),
        trade_count=42,
        is_final=close_time < now,
        source=FAKE_SOURCE,
    )


def kline_row(open_ms: int, tf: Timeframe, **over) -> list:
    """Binance-shaped kline row with synthetic numbers."""
    row = [
        open_ms,
        "100.00",
        "102.00",
        "98.00",
        "101.00",
        "10.500",
        open_ms + tf.milliseconds - 1,
        "1050.25",
        42,
        "5.0",
        "500.0",
        "0",
    ]
    for index, value in over.items():
        row[int(index.lstrip("i"))] = value
    return row


def contract(symbol: str, **over) -> ContractInfo:
    fields = dict(
        symbol=symbol,
        base_asset=symbol.removesuffix("USDT"),
        quote_asset="USDT",
        contract_type="PERPETUAL",
        status="TRADING",
    )
    fields.update(over)
    return ContractInfo(**fields)


class FakeAdapter(ExchangeAdapter):
    """In-memory exchange producing synthetic candles; records every call."""

    name = FAKE_EXCHANGE
    source = FAKE_SOURCE

    def __init__(self, contracts=None, *, now=NOW, listed_since=None, holes=(), fail_on=None):
        self.contracts = contracts or []
        self.now = now
        self.listed_since = listed_since
        self.holes = set(holes)  # open times the "exchange" does not have
        self.fail_on = fail_on  # ExchangeError raised by fetch_candles
        self.calls: list[dict] = []

    def check_connectivity(self):
        return ConnectivityReport(ok=True, exchange=self.name, server_time=self.now)

    def server_time(self):
        return self.now

    def list_contracts(self):
        if isinstance(self.fail_on, ExchangeError):
            raise self.fail_on
        return list(self.contracts)

    def fetch_candles(self, symbol, timeframe, *, start_time=None, end_time=None, limit=500):
        self.calls.append({"symbol": symbol, "tf": timeframe, "start": start_time, "end": end_time})
        if isinstance(self.fail_on, ExchangeError):
            raise self.fail_on
        start = start_time or (timeframe.floor(self.now) - timeframe.delta * (limit - 1))
        end = end_time or timeframe.floor(self.now)
        out, t = [], timeframe.floor(start)
        if t < start:
            t += timeframe.delta
        while t <= end and len(out) < limit:
            listed = self.listed_since is None or t >= self.listed_since
            if listed and t not in self.holes and t <= timeframe.floor(self.now):
                out.append(synthetic_candle(symbol, timeframe, t, now=self.now))
            t += timeframe.delta
        return out

    def close(self):
        pass


__all__ = ["from_millis"]
