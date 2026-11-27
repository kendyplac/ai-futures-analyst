"""Deterministic SYNTHETIC candles for analysis tests (source label ``synthetic_test_fixture``)."""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.market_data.models import Candle
from app.market_data.timeframes import Timeframe

START = datetime(2026, 1, 1, tzinfo=UTC)
SOURCE = "synthetic_test_fixture"


def candles_from_closes(closes, tf=Timeframe.H1, *, spread=0.5, volumes=None, start=START,
                        symbol="SYN-USDT-SWAP", exchange="okx", final=True):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        t = start + tf.delta * i
        hi, lo = max(o, c) + spread, min(o, c) - spread
        vol = volumes[i] if volumes is not None else 100.0
        out.append(Candle(
            exchange=exchange, symbol=symbol, timeframe=tf, open_time=t,
            close_time=t + tf.delta - timedelta(milliseconds=1),
            open=Decimal(str(round(o, 8))), high=Decimal(str(round(hi, 8))), low=Decimal(str(round(lo, 8))),
            close=Decimal(str(round(c, 8))), volume=Decimal(str(vol)), quote_volume=None, trade_count=None,
            is_final=final, source=SOURCE,
        ))
        prev = c
    return out


def trend_closes(n, slope, *, base=1000.0, wave=8.0, period=12):
    """Trend with a deterministic zig-zag so that swing highs/lows exist."""
    return [base + slope * i + wave * math.sin(2 * math.pi * i / period) for i in range(n)]


def flat_closes(n, *, base=1000.0, wave=2.0, period=10):
    return [base + wave * math.sin(2 * math.pi * i / period) for i in range(n)]


def now_after(candles, bars=0.5):
    tf = candles[-1].timeframe
    return candles[-1].close_time + tf.delta * bars
