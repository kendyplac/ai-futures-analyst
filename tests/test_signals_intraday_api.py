"""Stage 12: short-timeframe (5m / 15m) signals from data saved through the real repositories (SYNTHETIC candles and
open interest, REAL recorded macro calendar and news) - generation, closed candles only (no look-ahead, also for the
higher timeframes), stale and missing data, countertrend, derivatives at the signal resolution, storage, verification
and tamper detection, the read-only API and CLI parity - and the unchanged 1H / 4H behaviour. No network."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import app.signals.__main__ as cli
import app.signals.api as signals_api
from app.database import get_engine
from app.database.models import Signal
from app.main import app
from app.market_data.timeframes import Timeframe as T
from app.signals.repository import SignalRepository
from app.signals.service import generate, verify
from tests.signals_helpers import (
    AS_OF,
    RISING_OI,
    SYM,
    seed_candles,
    seed_macro,
    seed_news,
    seed_open_interest,
    settings,
)

UP = (6.0, {T.M5: 3.0, T.M15: 6.0})
DOWN = (-6.0, {T.M5: -3.0, T.M15: -6.0})
AGAINST_BOTH = (6.0, {T.M5: -3.0, T.M15: -6.0})  # short timeframes falling inside a rising 1h / 4h
LATER = AS_OF + timedelta(hours=3)


class Clock:
    def __init__(self, start=AS_OF + timedelta(minutes=1)):
        self.now = start

    def __call__(self):
        value = self.now
        self.now += timedelta(seconds=1)
        return value


@pytest.fixture
def client(engine, monkeypatch):
    s = settings()
    monkeypatch.setattr(signals_api, "get_settings", lambda: s)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.settings, c.repo = engine, s, SignalRepository(engine)
    yield c
    app.dependency_overrides.clear()


def seed(c, shape=UP, *, symbol=SYM, **kw):
    slope, slopes = shape
    seed_candles(c.engine, slope, intraday=True, slopes=slopes, symbol=symbol, **kw)
    seed_macro(c.engine, c.settings)
    seed_news(c.engine, c.settings)


def run(c, timeframe="5m", symbols=(SYM,), as_of=AS_OF, clock=None, dry_run=False):
    return generate(c.engine, c.settings, symbols=list(symbols), timeframe=timeframe, as_of=as_of,
                    clock=clock or Clock(), dry_run=dry_run)


def one(report):
    return report["signals"][0]


def get(c, path, **params):
    r = c.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def iso(t):
    return t.isoformat()


# ------------------------------------------------------------------ generation


@pytest.mark.parametrize("timeframe,shape,decision", [("5m", UP, "LONG"), ("15m", UP, "LONG"), ("5m", DOWN, "SHORT"),
                                                      ("15m", DOWN, "SHORT")])
def test_short_timeframe_signals_from_stored_data(client, timeframe, shape, decision):
    seed(client, shape)
    report = run(client, timeframe)
    s = one(report)
    assert s["decision"] == decision and report["rules_version"] == "signal-rules-intraday-1"
    row = client.repo.get(s["id"], as_of=LATER)
    assert (row.timeframe, row.rules_version, row.decision, row.as_of) == (timeframe, "signal-rules-intraday-1",
                                                                            decision, AS_OF)
    r = row.result
    assert r["timeframe"] == timeframe and r["coverage"] == 0.75 and r["execution_costs"]["atr_covers_cost_floor"]
    assert set(r["timeframe_alignment"]["timeframes"]) == ({"15m", "1h", "4h"} if timeframe == "5m" else {"1h", "4h"})
    assert r["components"]["derivatives"]["status"] == "missing"  # price vs OI is UNSUPPORTED below 1H in Stage 7.5
    assert set(row.inputs["technical"]) == {"status", "primary", "context"}
    assert row.inputs["technical"]["primary"]["timeframe"] == timeframe and verify(row)["verified"] is True
    assert {k: v["timeframe"] for k, v in row.inputs["technical"]["context"].items()} == (
        {"15m": "15m", "1h": "1h", "4h": "4h"} if timeframe == "5m" else {"1h": "1h", "4h": "4h"})


@pytest.mark.parametrize("last_volume,confirmed", [(100.0, False), (400.0, True)])
def test_breakouts_keep_their_volume_confirmation(last_volume, confirmed):
    """The snapshot records the Stage 5 range breakout with its own volume check (relative volume >= 1.5)."""
    import math

    from app.signals.inputs import _intraday_analysis
    from tests.ta_helpers import candles_from_closes

    n = 300
    closes = [60000 + 30 * math.sin(i / 5) for i in range(n - 1)] + [60400.0]  # a range, then a close above it
    rows = candles_from_closes(closes, T.M5, start=AS_OF - T.M5.delta * n, symbol=SYM, spread=20.0,
                               volumes=[100.0] * (n - 1) + [last_volume])
    r = _intraday_analysis(rows, T.M5, AS_OF)
    assert r["breakouts"] == [{"type": "CLOSE_ABOVE_RECENT_RANGE", "time": AS_OF - T.M5.delta,
                               "volume_above_average": confirmed}]
    assert r["relative_volume_last_candle"] == last_volume / 100 and r["atr_percent"] > 0


def test_countertrend_against_both_broader_trends_is_blocked(client):
    seed(client, AGAINST_BOTH)
    s = one(run(client, "5m", dry_run=True))
    assert s["decision"] == "NO_TRADE" and "countertrend_blocked" in s["no_trade_reasons"]
    al = s["result"]["timeframe_alignment"]
    assert al["signal_direction"] == "down" and al["conflicting"] == ["1h", "4h"] and al["countertrend"]


def test_the_1h_and_4h_signals_are_unchanged(client):
    """Same data, same as_of: the 1H signal is the Stage 11 result (rules, snapshot shape, score)."""
    seed(client, UP)
    seed_open_interest(client.engine, RISING_OI)
    s = one(run(client, "1H", dry_run=True))
    assert s["result"]["rules_version"] == "signal-rules-1" and set(s["inputs"]["technical"]) == {"status", "primary",
                                                                                                    "higher"}
    assert "open_interest" not in s["inputs"]["derivatives"] and "timeframe_alignment" not in s["result"]
    from app.signals.scoring import Params, score

    assert s["result"] == score(s["inputs"], Params.from_settings(client.settings))
    alias = one(run(client, "1h", dry_run=True))
    assert alias["timeframe"] == "1H" and alias["result"] == s["result"]


def test_closed_candles_only_also_for_higher_timeframes(client):
    seed(client, UP)
    before = one(run(client, "5m", dry_run=True))
    # later candles: a crash after as_of on every timeframe, and a 5m OI history seen later
    from app.market_data.repository import CandleRepository
    from tests.ta_helpers import candles_from_closes

    repo = CandleRepository(client.engine)
    for tf in (T.M5, T.M15, T.H1, T.H4):
        repo.save_candles(candles_from_closes([50000.0 - 400 * i for i in range(6)], tf, start=AS_OF, symbol=SYM,
                                              spread=90.0))
    after = one(run(client, "5m", dry_run=True))
    assert after["inputs"] == before["inputs"] and after["result"] == before["result"]
    # an as_of inside a 4h bar: the 4h context uses the last CLOSED 4h candle, never the forming one
    mid = AS_OF + timedelta(minutes=30)
    s = one(run(client, "5m", as_of=mid, clock=Clock(mid + timedelta(minutes=1)), dry_run=True))
    four = s["inputs"]["technical"]["context"]["4h"]
    assert four["last_close_time"] < iso(AS_OF) and s["inputs"]["technical"]["primary"]["last_close_time"] < iso(mid)


def test_stale_and_missing_short_timeframe_data(client):
    seed(client, UP)
    stale = AS_OF + timedelta(minutes=11)  # more than 2 bars after the last 5m candle; 15m still fresh
    s5 = one(run(client, "5m", as_of=stale, clock=Clock(stale + timedelta(minutes=1)), dry_run=True))
    assert s5["decision"] == "NO_TRADE" and "required_component_stale" in s5["no_trade_reasons"]
    s15 = one(run(client, "15m", as_of=stale, clock=Clock(stale + timedelta(minutes=1)), dry_run=True))
    assert s15["result"]["components"]["technical"]["status"] == "ok"
    seed_candles(client.engine, 6.0, symbol="ETH-USDT-SWAP")  # 1h / 4h / 1d only: no 5m or 15m candles
    eth = one(run(client, "5m", symbols=("ETH-USDT-SWAP",), dry_run=True))
    assert eth["decision"] == "NO_TRADE" and eth["result"]["components"]["technical"]["reason"] == "signal timeframe: NO_DATA"
    assert eth["result"]["timeframe_alignment"]["missing"] == ["15m"]  # 1h and 4h exist


def test_missing_candles_are_reported_not_filled(client):
    seed(client, UP)
    from sqlalchemy import delete

    from app.database.models import MarketCandle

    with client.engine.begin() as conn:  # remove three 5m candles in the recent past: a gap
        conn.execute(delete(MarketCandle).where(MarketCandle.timeframe == "5m", MarketCandle.open_time >= AS_OF - timedelta(hours=2),
                                                MarketCandle.open_time < AS_OF - timedelta(hours=2) + timedelta(minutes=15)))
    s = one(run(client, "5m", dry_run=True))
    dq = s["inputs"]["technical"]["primary"]["data_quality"]
    assert dq["missing_candles"] == 3 and dq["gaps"] == 1 and dq["excluded_before_last_gap"] > 0
    assert s["inputs"]["technical"]["primary"]["candle_count"] < 900  # only the candles after the gap are analysed


def test_derivatives_at_the_signal_resolution(client):
    seed(client, UP)
    seed_open_interest(client.engine, [1000 + 5 * i for i in range(40)], period="5m", bar=timedelta(minutes=5))
    s = one(run(client, "5m", dry_run=True))
    der = s["inputs"]["derivatives"]
    assert der["open_interest"]["status"] == "OK" and der["open_interest"]["period"] == "5m"
    assert der["open_interest"]["direction"] == "UP" and der["price_oi"]["status"] == "UNSUPPORTED"
    assert s["result"]["coverage"] == 0.75  # never filled with hourly price vs OI


def test_verification_detects_altered_rules_version_and_corruption(client):
    seed(client, UP)
    signal_id = one(run(client, "5m"))["id"]
    with client.engine.begin() as conn:
        conn.execute(update(Signal).where(Signal.id == signal_id).values(rules_version="signal-rules-1"))
    swapped = verify(client.repo.get(signal_id, as_of=LATER))
    assert swapped["verified"] is False  # the 1H rules cannot reproduce a 5m result
    with client.engine.begin() as conn:
        stored = conn.execute(Signal.__table__.select().where(Signal.id == signal_id)).one()
        conn.execute(update(Signal).where(Signal.id == signal_id).values(
            rules_version="signal-rules-intraday-1", params={k: v for k, v in stored.params.items() if k != "min_quality"}))
    corrupt = verify(client.repo.get(signal_id, as_of=LATER))
    assert corrupt["verified"] is False and "cannot be re-computed" in corrupt["reason"]
    with client.engine.begin() as conn:
        conn.execute(update(Signal).where(Signal.id == signal_id).values(params=stored.params))
        snap = {**stored.inputs, "technical": {**stored.inputs["technical"], "context": {}}}
        conn.execute(update(Signal).where(Signal.id == signal_id).values(inputs=snap))
    altered = verify(client.repo.get(signal_id, as_of=LATER))
    assert (altered["input_hash_matches"], altered["result_matches"], altered["verified"]) == (False, False, False)


def test_a_stored_short_timeframe_signal_never_changes(client):
    seed(client, UP)
    signal_id = one(run(client, "5m"))["id"]
    stored = client.repo.get(signal_id, as_of=LATER)
    seed_candles(client.engine, -1.0, intraday=True, last_end=AS_OF + timedelta(hours=2))  # new data arrives
    one(run(client, "5m", as_of=AS_OF + timedelta(hours=2), clock=Clock(AS_OF + timedelta(hours=2, minutes=1))))
    again = client.repo.get(signal_id, as_of=LATER + timedelta(hours=1))
    assert (again.result, again.inputs, again.input_hash) == (stored.result, stored.inputs, stored.input_hash)
    assert verify(again)["verified"] is True


# ------------------------------------------------------------------ API and CLI


def produce(c):
    seed(c, UP)
    ids = {tf: one(run(c, tf, clock=Clock(AS_OF + timedelta(minutes=1 + i))))["id"]
           for i, tf in enumerate(("5m", "15m", "1H"))}
    return ids


def test_api_filters_rules_and_explanation(client):
    ids = produce(client)
    latest = get(client, "/signals/latest", as_of=iso(LATER))
    assert {s["timeframe"] for s in latest["signals"]} == {"5m", "15m", "1H"}
    assert [s["id"] for s in get(client, "/signals/latest", as_of=iso(LATER), timeframe="5m")["signals"]] == [ids["5m"]]
    assert [s["id"] for s in get(client, "/signals/latest", as_of=iso(LATER), timeframe="1h")["signals"]] == [ids["1H"]]
    hist = get(client, "/signals/history", symbol=SYM, timeframe="15m", as_of=iso(LATER))
    assert [s["id"] for s in hist["signals"]] == [ids["15m"]]
    exp = get(client, f"/signals/{ids['5m']}/explanation", as_of=iso(LATER))
    assert exp["timeframe_alignment"]["signal_timeframe"] == "5m" and exp["execution_costs"][
        "validated_against_execution_costs"] is False
    assert exp["experimental"] and set(exp["components"]) == {"technical", "alignment", "derivatives", "news", "macro",
                                                               "ai"}
    from app.signals import scoring, scoring_intraday

    assert exp["meaning"] == scoring_intraday.MEANING and "experimental" in exp["meaning"]
    exp1 = get(client, f"/signals/{ids['1H']}/explanation", as_of=iso(LATER))
    assert "timeframe_alignment" not in exp1 and exp1["meaning"] == scoring.MEANING
    rules5 = get(client, "/signals/rules", timeframe="5m")
    assert rules5["rules_version"] == "signal-rules-intraday-1" and rules5["params"]["min_abs_score"] == 50
    assert get(client, "/signals/rules")["rules_version"] == "signal-rules-1"
    for path, params in (("/signals/latest", {"timeframe": "30m"}), ("/signals/rules", {"timeframe": "1M"}),
                         ("/signals/history", {"symbol": SYM, "timeframe": "15M"})):
        r = client.get(path, params=params)
        assert r.status_code == 422 and r.json()["error"]["category"] == "invalid_timeframe"
    assert get(client, f"/signals/{ids['15m']}/verify", as_of=iso(LATER))["verified"] is True


def test_cli_equals_the_api_for_short_timeframes(client, capsys):
    ids = produce(client)
    a = iso(LATER)
    cases = [(["latest", "--timeframe", "5m", "--as-of", a], ("/signals/latest", {"timeframe": "5m", "as_of": a})),
             (["history", "--symbol", SYM, "--timeframe", "15m", "--as-of", a],
              ("/signals/history", {"symbol": SYM, "timeframe": "15m", "as_of": a})),
             (["show", str(ids["5m"]), "--as-of", a], (f"/signals/{ids['5m']}", {"as_of": a})),
             (["explain", str(ids["15m"]), "--as-of", a], (f"/signals/{ids['15m']}/explanation", {"as_of": a})),
             (["verify", str(ids["5m"]), "--as-of", a], (f"/signals/{ids['5m']}/verify", {"as_of": a})),
             (["rules", "--timeframe", "15m"], ("/signals/rules", {"timeframe": "15m"})),
             (["latest", "--timeframe", "4h", "--as-of", a], ("/signals/latest", {"timeframe": "4H", "as_of": a}))]
    for argv, (path, params) in cases:
        code = cli.main(argv, engine=client.engine)
        out = capsys.readouterr().out
        assert code == 0 and json.loads(out) == get(client, path, **params), argv


def test_cli_generate_short_timeframes(client, capsys):
    seed(client, UP)
    code = cli.main(["generate", "--symbols", SYM, "--timeframe", "15m", "--as-of", iso(AS_OF)], engine=client.engine,
                    clock=Clock())
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["timeframe"] == "15m" and report["signals"][0]["decision"] == "LONG"
    with pytest.raises(SystemExit) as exc:
        cli.main(["generate", "--symbols", SYM, "--timeframe", "30m"], engine=client.engine)
    assert exc.value.code == 2
    code = cli.main(["generate", "--symbols", SYM, "--timeframe", "1h", "--as-of", iso(AS_OF), "--dry-run"],
                    engine=client.engine, clock=Clock())
    assert code == 0 and json.loads(capsys.readouterr().out)["timeframe"] == "1H"
