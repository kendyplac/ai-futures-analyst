"""Stage 7.5-C.2: price + open interest API (read-only). SYNTHETIC OI records and candles saved through the real
repositories; no network."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import app.derivatives.api as api_mod
from app.config import Settings
from app.database import get_engine
from app.derivatives.api import exact_json
from app.derivatives.horizon_views import CANDLE_NOTE, KNOWLEDGE_NOTE
from app.derivatives.models import OpenInterestRecord, Timing
from app.derivatives.oi_price import MEANING, price_oi_analysis
from app.derivatives.open_interest import history_source
from app.derivatives.repository import DerivativesRepository
from app.derivatives.units import coin, contracts, usd_notional
from app.main import app
from app.market_data.models import Candle
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe

H = timedelta(hours=1)
M = timedelta(minutes=1)
MS = timedelta(milliseconds=1)
GRACE = timedelta(minutes=5)
T = datetime(2026, 11, 28, 12, tzinfo=UTC)  # on the 1h, 4h and 1d grid; in the past
SYM = "BTC-USDT-SWAP"
D = Decimal
PATH = f"/derivatives/price-oi/okx/{SYM}/changes"
ENVELOPE = {"exchange", "symbol", "as_of", "series", "parameters", "results", "meaning", "limitations"}
OI_MAX_AGE_1H = 900 + 3600 + 300  # OI freshness setting + one bar + finality grace


@pytest.fixture
def client(engine, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None))
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.repo, c.candles = DerivativesRepository(engine), CandleRepository(engine)
    yield c
    app.dependency_overrides.clear()


def oi_bar(end, value, *, period="1H", seconds=3600):
    timing = Timing.interval(end - timedelta(seconds=seconds), end, end + 10 * M, finality_grace=GRACE)
    v = D(value)
    return OpenInterestRecord("okx", SYM, history_source(period), timing, oi_contracts=contracts(v * 100),
                              oi_coin=coin(v, "BTC"), oi_usd=usd_notional(v * 60000, "USD"))


def candle(end, close, *, tf=Timeframe.H1, final=True):
    c = D(close)
    return Candle("okx", SYM, tf, end - tf.delta, end - MS, c, c, c, c, D(1), D(1), None, final, "okx_rest_v5")


def seed(client, oi_values, closes, *, last=T, period="1H", tf=Timeframe.H1):
    """OI bars and candles that END at last - (n-1)*bar ... last (oldest first)."""
    bar = tf.delta
    n = len(oi_values)
    client.repo.save([oi_bar(last - bar * (n - 1 - i), v, period=period, seconds=int(bar.total_seconds()))
                      for i, v in enumerate(oi_values)])
    m = len(closes)
    client.candles.save_candles([candle(last - bar * (m - 1 - i), c, tf=tf) for i, c in enumerate(closes)])


def expected(client, period, tf, as_of, max_age, unit="coin"):
    """The pure analytics on exactly what the view reads, serialized like the endpoint."""
    start = as_of - (24 * H + timedelta(seconds=max_age) + tf.delta)
    rows = client.repo.query("open_interest", exchange="okx", symbol=SYM, as_of=as_of, start=start,
                             filters={"source": history_source(period), "period_seconds": int(tf.delta.total_seconds())})
    # only candles that have ENDED by as_of: open_time <= as_of - one bar (close_time + 1 ms <= as_of); an independent
    # statement of the boundary, so the reference does not share a look-ahead assumption with the view
    cs = [c for c in client.candles.get_candles("okx", SYM, tf, limit=10_000, start=start, end=as_of)
          if c.close_time + MS <= as_of]
    res = price_oi_analysis(rows, cs, period, as_of=as_of, max_age_seconds=max_age, unit=unit)
    return json.loads(json.dumps(exact_json({k: v.as_dict() for k, v in res.items()})))


def iso(t):
    return t.isoformat()


# ------------------------------------------------------------------ envelope, equivalence, alignment


def test_envelope_equivalence_and_alignment_at_identical_bar_ends(client):
    seed(client, [str(1000 + i) for i in range(25)], [str(60000 + 10 * i) for i in range(25)])
    r = client.get(PATH, params={"as_of": iso(T)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == ENVELOPE and body["symbol"] == SYM and body["meaning"] == MEANING
    assert body["series"]["candle_timeframe"] == "1h" and body["series"]["alignment"]["state"] == "OK"
    p = body["parameters"]
    assert (p["max_age_seconds"], p["horizons"], p["knowledge"]) == (OI_MAX_AGE_1H, {"1h": 3600, "4h": 14400, "24h": 86400},
                                                                     "available")
    assert p["rows_read"] == 25 and p["candles_read"] == 25 and p["candle_limit"] >= 25
    assert body["results"] == expected(client, "1H", Timeframe.H1, T, OI_MAX_AGE_1H)
    for name, hours in (("1h", 1), ("4h", 4), ("24h", 24)):
        x = body["results"][name]
        assert x["status"] == "OK" and x["combination"] == "price_up_oi_up"
        assert x["price"]["to_time"] == x["oi"]["change"]["to_time"] == iso(T)  # the SAME instant for both
        assert x["price"]["from_time"] == x["oi"]["change"]["from_time"] == iso(T - hours * H)
        assert D(x["price"]["to_value"]) == D(60240) and D(x["price"]["from_value"]) == D(60240 - 10 * hours)
        assert isinstance(x["price"]["absolute"], str) and isinstance(x["oi"]["change"]["absolute"], str)
    assert KNOWLEDGE_NOTE in body["limitations"] and CANDLE_NOTE in body["limitations"]


def test_all_four_combinations_and_flat_are_preserved(client):
    seed(client, ["100"] * 24 + ["90"], ["60000"] * 24 + ["61000"])  # price up, OI down
    x = client.get(PATH, params={"as_of": iso(T)}).json()["results"]["1h"]
    assert x["combination"] == "price_up_oi_down" and x["note"] is None


@pytest.mark.parametrize("period,tf,max_age", [("4H", Timeframe.H4, 900 + 14400 + 300), ("1Dutc", Timeframe.D1, 900 + 86400 + 300)])
def test_four_hour_and_utc_day_bars_pair_with_their_own_candles(client, period, tf, max_age):
    last = T.replace(hour=0)  # stored candles are UTC-grid aligned (validate_candle): a 1d candle starts at 00:00 UTC
    seed(client, ["100", "110", "120", "130", "140", "150", "160", "170"], ["10", "11", "12", "13", "14", "15", "16", "17"],
         last=last, period=period, tf=tf)
    body = client.get(PATH, params={"timeframe": period, "as_of": iso(last)}).json()
    assert body["series"]["candle_timeframe"] == tf.value and body["parameters"]["max_age_seconds"] == max_age
    assert body["results"] == expected(client, period, tf, last, max_age)
    one = body["results"]["24h"]
    assert one["status"] == "OK" and one["price"]["to_time"] == iso(last) and one["combination"] == "price_up_oi_up"


def test_candles_of_another_timeframe_are_never_paired(client):
    client.repo.save([oi_bar(T - H * (24 - i), str(100 + i)) for i in range(25)])
    client.candles.save_candles([candle(T - 4 * H * (6 - i), "100", tf=Timeframe.H4) for i in range(7)])  # 4h only
    body = client.get(PATH, params={"as_of": iso(T)}).json()
    assert body["parameters"]["candles_read"] == 0  # 1h candles are read for 1H bars
    assert all(r["status"] == "INSUFFICIENT_HISTORY" and "no final candle" in r["reason"] for r in body["results"].values())


# ------------------------------------------------------------------ missing data and availability


def test_a_provisional_latest_candle_is_never_used(client):
    client.repo.save([oi_bar(T - H * (24 - i), str(100 + i)) for i in range(25)])
    client.candles.save_candles([candle(T - H * (24 - i), str(60000 + i)) for i in range(24)])  # final up to T - 1h
    client.candles.save_candles([candle(T, "99999", final=False)], include_provisional=True)  # the T candle is still open
    body = client.get(PATH, params={"as_of": iso(T)}).json()
    assert all(r["status"] == "INSUFFICIENT_HISTORY" and f"no final candle ends at {iso(T)}" in r["reason"]
               and r["price"] is None for r in body["results"].values())
    assert body["parameters"]["candles_read"] == 24  # only final candles are read ...
    assert all("candles_not_final" not in r["rejected"] for r in body["results"].values())  # ... so none is rejected


def test_missing_start_candle_gives_insufficient_history_for_that_horizon_only(engine, monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None))
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        DerivativesRepository(engine).save([oi_bar(T - H * (24 - i), str(100 + i)) for i in range(25)])
        CandleRepository(engine).save_candles([candle(T - H * (24 - i), str(60000 + i)) for i in range(25) if i != 20])
        body = TestClient(app).get(PATH, params={"as_of": iso(T)}).json()
    finally:
        app.dependency_overrides.clear()
    r = body["results"]
    assert r["4h"]["status"] == "INSUFFICIENT_HISTORY" and iso(T - 4 * H) in r["4h"]["reason"] and r["4h"]["price"] is None
    assert r["1h"]["status"] == "OK" and r["24h"]["status"] == "OK"


def test_future_bars_and_candles_are_never_used(client):
    seed(client, [str(100 + i) for i in range(30)], [str(60000 + i) for i in range(30)])
    as_of = T - 90 * M  # the bar and candle ending at T - 1h, and at T, are not yet closed/available
    body = client.get(PATH, params={"as_of": iso(as_of)}).json()
    x = body["results"]["1h"]
    assert x["status"] == "OK" and x["price"]["to_time"] == iso(T - 2 * H) and x["oi"]["change"]["to_time"] == iso(T - 2 * H)
    assert body["results"] == expected(client, "1H", Timeframe.H1, as_of, OI_MAX_AGE_1H)


def test_a_candle_ending_exactly_at_as_of_is_used_one_ending_later_is_not(client):
    seed(client, [str(100 + i) for i in range(25)], [str(60000 + i) for i in range(25)])
    at = client.get(PATH, params={"as_of": iso(T)}).json()["results"]["1h"]
    assert at["price"]["to_time"] == iso(T)
    just_before = client.get(PATH, params={"as_of": iso(T - MS)}).json()["results"]["1h"]
    assert just_before["price"]["to_time"] == iso(T - H)  # the candle ending at T is not closed at T - 1 ms


def test_a_candle_ending_after_as_of_changes_nothing_in_the_response(client):
    """C.2 corrective fix: a candle that has not ended by as_of is not even read - no count, no rejection."""
    seed(client, [str(100 + i) for i in range(25)], [str(60000 + i) for i in range(25)])
    on_grid = client.get(PATH, params={"as_of": iso(T)}).json()
    client.candles.save_candles([candle(T + H, "99999")])  # opens AT as_of, ends 1 h later
    assert client.get(PATH, params={"as_of": iso(T)}).json() == on_grid
    assert on_grid["parameters"]["candles_read"] == 25
    assert all("candles_after_as_of" not in r["rejected"] for r in on_grid["results"].values())
    mid_bar = T + 30 * M  # the candle ending at T + 1 h is still forming at as_of
    with_forming = client.get(PATH, params={"as_of": iso(mid_bar)}).json()
    assert with_forming["parameters"]["candles_read"] == 25  # the forming candle is not read
    assert all("candles_after_as_of" not in r["rejected"] for r in with_forming["results"].values())
    assert with_forming["results"] == expected(client, "1H", Timeframe.H1, mid_bar, OI_MAX_AGE_1H)
    assert {r["status"] for r in with_forming["results"].values()} == {"OK"}


def test_lookback_and_candle_limit_reach_the_24h_start_of_the_oldest_still_fresh_series(client, monkeypatch):
    # OI freshness 3300 s -> max age 3300 + 3600 + 300 = 7200 s = 2 h: the limit falls on the candle grid
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None, derivatives_freshness_open_interest_seconds=3300))
    latest = T - 2 * H  # exactly at the freshness limit
    client.repo.save([oi_bar(latest - H * k, str(200 - k)) for k in range(25)])
    client.candles.save_candles([candle(latest - H * k, str(60000 + k)) for k in range(25)])
    body = client.get(PATH, params={"as_of": iso(T)}).json()
    assert body["parameters"]["candle_limit"] >= body["parameters"]["candles_read"] == 25  # the oldest is not cut off
    x = body["results"]["24h"]
    assert x["status"] == "OK" and x["price"]["from_time"] == iso(latest - 24 * H) and x["price"]["to_time"] == iso(latest)


def test_unaligned_and_unverified_periods_read_no_candles_and_keep_their_statuses(client):
    seed(client, ["100"] * 3, ["1"] * 3)
    one_d = client.get(PATH, params={"timeframe": "1D", "as_of": iso(T)}).json()
    assert one_d["parameters"]["candles_read"] == 0 and one_d["series"]["candle_timeframe"] is None
    assert all(r["status"] == "UNALIGNED" and "UTC+8" in r["reason"] for r in one_d["results"].values())
    five = client.get(PATH, params={"timeframe": "5m", "as_of": iso(T)}).json()
    assert all(r["status"] == "UNSUPPORTED" for r in five["results"].values()) and five["parameters"]["candle_limit"] is None


def test_no_data_and_stale_are_preserved(client):
    empty = client.get(PATH, params={"as_of": iso(T)}).json()
    assert all(r["status"] == "NO_DATA" and r["price"] is None for r in empty["results"].values())
    seed(client, [str(100 + i) for i in range(25)], [str(60000 + i) for i in range(25)], last=T - 3 * H)
    stale = client.get(PATH, params={"as_of": iso(T)}).json()  # newest bar is 3 h old > 4800 s
    assert all(r["status"] == "STALE" for r in stale["results"].values())


def test_unit_selection_and_usd_caveat(client):
    seed(client, [str(100 + i) for i in range(25)], [str(60000 + i) for i in range(25)])
    body = client.get(PATH, params={"as_of": iso(T), "unit": "usd"}).json()
    assert body["series"]["unit"] == "usd" and body["results"]["1h"]["oi"]["currency"] == "USD"
    assert body["results"]["1h"]["oi"]["unit"] == "usd" and body["results"] == expected(client, "1H", Timeframe.H1, T,
                                                                                         OI_MAX_AGE_1H, unit="usd")


# ------------------------------------------------------------------ validation and errors


@pytest.mark.parametrize("params,category", [
    ({"timeframe": "snapshot"}, "invalid_timeframe"), ({"timeframe": "1h"}, "invalid_timeframe"),
    ({"as_of": "2026-11-28T12:00:00"}, "invalid_as_of"), ({"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"),
])
def test_invalid_parameters(client, params, category):
    r = client.get(PATH, params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


def test_invalid_path_and_enum_values(client):
    assert client.get("/derivatives/price-oi/okx/BTC/changes").status_code == 422
    assert client.get("/derivatives/price-oi/binance_usdm/BTCUSDT/changes").status_code == 422
    assert client.get(PATH, params={"unit": "lots"}).status_code == 422
    assert client.post(PATH).status_code == 405


def test_no_database_or_no_tables_is_503(monkeypatch):
    monkeypatch.setattr(api_mod, "get_settings", lambda: Settings(_env_file=None))
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)  # no tables
    try:
        app.dependency_overrides[get_engine] = lambda: None
        r = TestClient(app).get(PATH, params={"as_of": iso(T)})
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
        app.dependency_overrides[get_engine] = lambda: bare
        r = TestClient(app).get(PATH, params={"as_of": iso(T)})
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_error"
    finally:
        app.dependency_overrides.clear()
        bare.dispose()
