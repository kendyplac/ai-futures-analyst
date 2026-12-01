"""Stage 12: market-data integrity on the short timeframes 5m and 15m - OKX paging without duplicates, the REAL recorded
15m wire format (UTC, closed vs forming candle), grid validation, idempotent storage, missing-candle detection, closed
candles only, staleness after two bars, and the Stage 5 analysis API at 5m / 15m. Mock transports only; no network."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.market_data.gaps import find_missing_ranges
from app.market_data.models import Candle
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe, to_millis
from app.market_data.validation import CandleValidationError, validate_candle
from app.technical_analysis.engine import analyze_series
from app.technical_analysis.series import build_series
from tests.ta_helpers import candles_from_closes, trend_closes
from tests.test_okx_adapter import counting, make_okx, real

LATEST = datetime(2026, 11, 27, 12, 45, tzinfo=UTC)


def server(tf: Timeframe, total: int = 1500, recent_window: int = 400):
    step = tf.milliseconds
    newest = to_millis(tf.floor(LATEST))
    all_ts = [newest - i * step for i in range(total)]

    def serve(n, request):
        p = request.url.params
        recent = request.url.path.endswith("/market/candles")
        assert p["bar"] == tf.value and int(p["limit"]) <= (300 if recent else 100)
        pool = all_ts[:recent_window] if recent else all_ts
        after = int(p["after"]) if "after" in p else None
        rows = [t for t in pool if after is None or t < after][: int(p["limit"])]
        data = [[str(t), "100", "102", "98", "101", "50", "0.5", "50", "1" if t != newest else "0"] for t in rows]
        return httpx.Response(200, json={"code": "0", "msg": "", "data": data})

    return counting(serve), all_ts


@pytest.mark.parametrize("tf", [Timeframe.M5, Timeframe.M15])
def test_okx_paging_on_short_timeframes(tf):
    handler, all_ts = server(tf)
    candles = make_okx(handler).fetch_candles("BTC-USDT-SWAP", tf, limit=1000)
    times = [to_millis(c.open_time) for c in candles]
    assert len(times) == len(set(times)) == 1000 and times == sorted(times)
    assert times[-1] == all_ts[0] and times[0] == all_ts[999]
    assert all(t2 - t1 == tf.milliseconds for t1, t2 in pairwise(times))  # no hole, no overlap
    assert all(c.open_time.tzinfo == UTC and c.close_time == c.open_time + tf.delta - timedelta(milliseconds=1)
               for c in candles)
    assert candles[-1].is_final is False and all(c.is_final for c in candles[:-1])  # the forming candle is flagged


def test_the_real_15m_wire_format():
    okx = make_okx(counting(lambda n, r: httpx.Response(200, json=real("candles_15m"))))
    candles = okx.fetch_candles("BTC-USDT-SWAP", Timeframe.M15, limit=6)  # the recording holds six rows
    assert len(candles) == 6 and all(c.timeframe == Timeframe.M15 for c in candles)
    assert all(c.open_time.minute % 15 == 0 and c.open_time.second == 0 and c.open_time.tzinfo == UTC for c in candles)
    raw_newest = real("candles_15m")["data"][0]
    assert to_millis(candles[-1].open_time) == int(raw_newest[0])
    assert candles[-1].is_final == (raw_newest[8] == "1")
    times = [c.open_time for c in candles]
    assert all(b - a == Timeframe.M15.delta for a, b in pairwise(times))


def candle(tf: Timeframe, open_time: datetime, close="100") -> Candle:
    c = Decimal(close)
    return Candle("okx", "BTC-USDT-SWAP", tf, open_time, open_time + tf.delta - timedelta(milliseconds=1), c, c, c, c,
                  Decimal(1), None, None, True, "test")


@pytest.mark.parametrize("tf,good,bad", [(Timeframe.M5, 5, 3), (Timeframe.M15, 30, 5)])
def test_grid_validation(tf, good, bad):
    base = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    validate_candle(candle(tf, base + timedelta(minutes=good)))
    with pytest.raises(CandleValidationError, match="aligned"):
        validate_candle(candle(tf, base + timedelta(minutes=bad)))


def test_storage_is_idempotent_and_gaps_are_found(engine):
    repo = CandleRepository(engine)
    start = datetime(2026, 11, 27, 0, 0, tzinfo=UTC)
    rows = [candle(Timeframe.M5, start + timedelta(minutes=5 * i), str(100 + i)) for i in range(24)]
    rows = rows[:10] + rows[13:]  # three missing 5m candles
    repo.save_candles(rows)
    repo.save_candles(rows)  # the same candles again: no duplicates
    stored = repo.get_candles("okx", "BTC-USDT-SWAP", Timeframe.M5, limit=100)
    assert len(stored) == 21 and [r.open_time for r in stored] == sorted(r.open_time for r in stored)
    gaps = find_missing_ranges([r.open_time for r in stored], Timeframe.M5, start, start + timedelta(minutes=115))
    assert [(g.start, g.end) for g in gaps] == [(start + timedelta(minutes=50), start + timedelta(minutes=60))]


def test_series_closed_candles_gaps_and_staleness_on_5m():
    tf = Timeframe.M5
    start = datetime(2026, 11, 26, 0, 0, tzinfo=UTC)
    rows = candles_from_closes(trend_closes(300, 0.5, base=60000.0), tf, start=start, symbol="BTC-USDT-SWAP")
    end = rows[-1].close_time + timedelta(milliseconds=1)
    mid = end - timedelta(minutes=2)  # inside the last candle: it is not closed yet
    series = build_series(rows, tf, now=mid)
    assert len(series) == 299 and series.unclosed_excluded == 1
    with_gap = build_series(rows[:100] + rows[104:], tf, now=end)
    assert with_gap.missing_candles == 4 and len(with_gap) == 196 and with_gap.excluded_before_last_gap == 100
    fresh = analyze_series(build_series(rows, tf, now=end), end)
    assert fresh["freshness"] == {"status": "FRESH", "age_seconds": 0.0, "max_age_seconds": 600}
    late = end + timedelta(minutes=11)
    stale = analyze_series(build_series(rows, tf, now=late), late)
    assert stale["freshness"]["status"] == "STALE" and "STALE_DATA" in {w["code"] for w in stale["warnings"]}


def test_short_timeframes_are_configured_by_default():
    s = Settings(_env_file=None)
    assert {"5m", "15m", "1h", "4h"} <= set(s.market_timeframes)
    assert (s.history_lookback_days["5m"], s.history_lookback_days["15m"]) == (14, 30)


def test_the_stage_5_analysis_api_on_short_timeframes(engine):
    from app.database import get_engine
    from app.main import app

    repo = CandleRepository(engine)
    now = datetime.now(UTC)
    for tf in (Timeframe.M5, Timeframe.M15):
        end = tf.floor(now)
        n = 300
        repo.save_candles(candles_from_closes(trend_closes(n, 1.0, base=60000.0), tf, start=end - tf.delta * n,
                                              symbol="BTC-USDT-SWAP"))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        r = TestClient(app).get("/analysis/okx/BTC-USDT-SWAP", params={"timeframes": "5m,15m"})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body["timeframes"]) == {"5m", "15m"} and body["timeframes"]["5m"]["candle_count"] == 300
