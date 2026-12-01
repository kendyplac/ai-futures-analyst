"""Shared helpers for the Stage 11 signal tests: SYNTHETIC candles and open-interest bars saved through the real
repositories, the REAL recorded macro calendar and news fixtures collected before ``as_of``, and builders of pure
input snapshots for the scoring rules. No network."""

import copy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.config import Settings
from app.derivatives.models import OpenInterestRecord, Timing
from app.derivatives.open_interest import history_source
from app.derivatives.repository import DerivativesRepository
from app.derivatives.units import coin, contracts, usd_notional
from app.macro.collector import MacroCollector
from app.macro.repository import MacroRepository
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.news.collector import NewsCollector
from app.news.repository import NewsRepository
from tests import macro_helpers, news_helpers
from tests.ta_helpers import candles_from_closes, trend_closes

SYM = "BTC-USDT-SWAP"
AS_OF = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)  # on the 1h / 4h / 1d grid, before the wall clock
GRACE = timedelta(minutes=5)


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{"news_enabled": True, "macro_enabled": True, **overrides})


def seed_candles(engine, slope: float, *, last_end: datetime = AS_OF, symbol: str = SYM, n1h: int = 900,
                 n4h: int = 900, n1d: int = 400, intraday: bool = False, slopes: dict | None = None) -> None:
    """Trending candles on 1h, 4h and 1d (and 5m / 15m with ``intraday``) that END at ``last_end`` (the last one
    closes 1 ms before it). ``slopes`` overrides the per-bar slope of single timeframes, e.g. {Timeframe.H4: -12}."""
    repo = CandleRepository(engine)
    plan = [(Timeframe.H1, n1h, slope), (Timeframe.H4, n4h, slope * 4), (Timeframe.D1, n1d, slope * 24)]
    if intraday:
        plan = [(Timeframe.M5, 900, slope / 12), (Timeframe.M15, 900, slope / 4), *plan]
    for tf, n, s in plan:
        s = (slopes or {}).get(tf, s)
        end = tf.floor(last_end)  # daily candles end at midnight
        start = end - tf.delta * n
        short = tf in (Timeframe.M5, Timeframe.M15)
        wave = 40.0 if tf == Timeframe.H1 else (30.0 if short else 80.0)
        closes = trend_closes(n, s, base=60000.0, wave=wave, period=12)
        # short timeframes get a realistic bar range (ATR around 0.3 % of price) so the cost floor can be passed
        repo.save_candles(candles_from_closes(closes, tf, start=start, symbol=symbol, spread=90.0 if short else 5.0))


def seed_open_interest(engine, values: list[float], *, last_end: datetime = AS_OF, symbol: str = SYM,
                       period: str = "1H", bar: timedelta = timedelta(hours=1)) -> None:
    """OI history bars ending at last_end - (n-1) bars ... last_end, available 10 minutes after their end."""
    n = len(values)
    rows = []
    for i, v in enumerate(values):
        end = last_end - bar * (n - 1 - i)
        timing = Timing.interval(end - bar, end, end + timedelta(minutes=10), finality_grace=GRACE)
        d = Decimal(str(v))
        rows.append(OpenInterestRecord("okx", symbol, history_source(period), timing, oi_contracts=contracts(d * 100),
                                       oi_coin=coin(d, symbol.split("-")[0]), oi_usd=usd_notional(d * 60000, "USD")))
    DerivativesRepository(engine).save(rows)


def seed_macro(engine, s, at: datetime = AS_OF - timedelta(hours=2)) -> None:
    MacroCollector(s, MacroRepository(engine), fetcher=macro_helpers.FakeFetcher(), clock=lambda: at).collect()


def seed_news(engine, s, at: datetime = news_helpers.T0) -> None:
    NewsCollector(s, NewsRepository(engine), fetcher=news_helpers.FakeFetcher(), okx=news_helpers.FakeOkx(),
                  clock=lambda: at, sleep=lambda x: None, pacing_clock=iter(range(0, 10**6, 3)).__next__).collect()


def seed_market(engine, s, slope: float, oi: list[float], **kw) -> None:
    seed_candles(engine, slope, **kw)
    seed_open_interest(engine, oi, **{k: v for k, v in kw.items() if k in ("last_end", "symbol")})
    seed_macro(engine, s)
    seed_news(engine, s)


RISING_OI = [1000 + 10 * i for i in range(30)]


# ------------------------------------------------------------------ pure input snapshots


def tf_analysis(classification="BULLISH_TREND", votes=3, *, timeframe="1h", fresh=True, rsi=60.0, macd=5.0,
                volatility="NORMAL_VOLATILITY", status="OK") -> dict:
    return {"timeframe": timeframe, "status": status,
            "freshness": {"status": "FRESH" if fresh else "STALE", "age_seconds": 1800.0 if fresh else 99999.0,
                          "max_age_seconds": 7200},
            "candle_count": 900, "trend": {"classification": classification, "score": votes,
                                           "votes": {"ema_alignment": 1}, "reason": "test"},
            "rsi_14": {"value": rsi, "status": "OK"}, "macd_histogram": {"value": macd, "status": "OK"},
            "adx_14": {"value": 30.0, "status": "OK"}, "volatility_state": volatility, "structure": "UPTREND",
            "states": [classification]}


BASE_INPUTS = {
    "instrument": {"exchange": "okx", "symbol": SYM, "currency": "BTC", "timeframe": "1H", "as_of": AS_OF.isoformat()},
    "technical": {"status": "available", "primary": tf_analysis(), "higher": tf_analysis(timeframe="4h")},
    "derivatives": {"status": "available", "horizon": "4h",
                    "price_oi": {"status": "OK", "reason": None, "combination": "price_up_oi_up", "note": None,
                                 "price_change_percent": "1.2", "oi_change_percent": "2.5"},
                    "funding": {"status": "OK", "reason": None, "rate_8h_equivalent": "0.0001", "sign": "POSITIVE",
                                "age_seconds": 3600.0},
                    "long_short": {"status": "OK", "reason": None, "dataset": "accounts", "to_long_share": "0.62"},
                    "liquidations": {"status": "NO_DATA", "reason": "no stream", "distribution": None}},
    "news": {"status": "available", "currency": "BTC", "hours": 24, "coverage_hours": 48, "coverage_ok": True,
             "items_total": 0, "items": []},
    "macro": {"status": "available", "coverage": {"status": "OK", "events_known": 900, "horizon_end": "2026-12-31"},
              "crypto_volatility_risk": {"score": 0, "level": "none"}, "market_wide_risk": {"score": 0, "level": "none"},
              "active_events": [], "next_high_impact_event": None},
    "ai": {"status": "available", "classifications": [], "commentary": None},
}


def inputs(**changes) -> dict:
    """BASE_INPUTS (a clear LONG) with nested changes: inputs(**{"derivatives.price_oi.combination": "..."})."""
    out = copy.deepcopy(BASE_INPUTS)
    for path, value in changes.items():
        node = out
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return out


def news_item(direction: str, weight: tuple = (100, 80, 90, 100)) -> dict:
    r, i, c, f = weight
    return {"id": 1, "title": "t", "source": "okx_announcements", "effective_at": AS_OF.isoformat(),
            "association": "direct", "direction": direction, "relevance": r, "impact": i, "confidence": c,
            "freshness": f}
