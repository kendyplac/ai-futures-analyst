"""Stage 13: backtests on stored data through the real repositories (synthetic candles and open interest, recorded
macro calendar and news) - replay with the PRODUCTION engines, lookahead protection, macro / AI modes, storage,
integrity and tamper detection, immutability, interruption, replay verification, out-of-sample isolation, multiple
symbols, the read-only API, CLI parity and the migration. The account is a HYPOTHETICAL simulation account."""

import json
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

import app.backtesting.__main__ as cli
from app.backtesting import replay as replay_mod
from app.backtesting.config import build
from app.backtesting.repository import BacktestRepository, RunNotRunning
from app.backtesting.service import execute, load_market, run, verify, verify_replay
from app.database import get_engine
from app.database.models import (
    BacktestDecision,
    BacktestRun,
    BacktestTrade,
    RiskAssessment,
    Signal,
)
from app.derivatives.repository import DerivativesRepository
from app.main import app
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe as T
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
from tests.ta_helpers import candles_from_closes

START = AS_OF - timedelta(hours=10)
NOW = AS_OF + timedelta(days=1)
ETH = "ETH-USDT-SWAP"


class Clock:
    def __init__(self, start=AS_OF + timedelta(hours=2)):
        self.now = start

    def __call__(self):
        value = self.now
        self.now += timedelta(seconds=1)
        return value


@pytest.fixture
def client(engine, monkeypatch):
    s = settings()
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.settings, c.repo = engine, s, BacktestRepository(engine)
    seed_candles(engine, 6.0, intraday=True, slopes={T.M5: 3.0, T.M15: 6.0})
    seed_open_interest(engine, RISING_OI)
    seed_macro(engine, s)
    seed_news(engine, s)
    yield c
    app.dependency_overrides.clear()


def cfg(c, **kw):
    values = {"symbols": [SYM], "timeframes": ["1H"], "start": START, "end": AS_OF, "fractional_units": True, **kw}
    return build(c.settings, now=NOW, **values)


def get(c, path, expect=200, **params):
    r = c.get(path, params=params)
    assert r.status_code == expect, r.text
    return r.json()


# ------------------------------------------------------------------ replay and point in time


def test_replay_is_the_production_engine(client):
    """strict macro + point-in-time AI: exactly the production parameters and inputs, so every replayed signal
    equals what production computes at that time."""
    from app.signals.service import compute

    out = execute(client.engine, client.settings, cfg(client, macro_mode="strict", ai_mode="point_in_time"))
    assert len(out["decisions"]) == 10
    for d in out["decisions"][::3]:
        from datetime import datetime

        prod = compute(client.engine, client.settings, symbol=SYM, timeframe="1H",
                       as_of=datetime.fromisoformat(d["decision_time"]))
        r = prod["result"]
        assert (d["signal"]["decision"], d["signal"]["score"], d["signal"]["reasons"], d["signal"]["input_hash"]) \
            == (r["decision"], r["score"], [x["rule"] for x in r["no_trade_reasons"]], prod["input_hash"])


def test_macro_mode_is_explicit(client):
    strict = execute(client.engine, client.settings, cfg(client, macro_mode="strict"))
    early = [d for d in strict["decisions"] if d["decision_time"] < (AS_OF - timedelta(hours=2)).isoformat()]
    assert early and all("macro_risk_unknown" in d["signal"]["reasons"] for d in early)  # unknown -> blocked
    relaxed = execute(client.engine, client.settings, cfg(client))
    assert not any("macro_risk_unknown" in d["signal"]["reasons"] for d in relaxed["decisions"])
    assert relaxed["meta"]["parameters"]["signal"]["1H"]["require_macro_coverage"] is False
    assert strict["meta"]["parameters"]["signal"]["1H"]["require_macro_coverage"] is True


def test_ai_is_disabled_by_default(client, monkeypatch):
    seen = []
    from app.signals import rules

    original = rules.score_for

    def spy(timeframe, inputs, params):
        seen.append(inputs["ai"])
        return original(timeframe, inputs, params)

    monkeypatch.setattr(rules, "score_for", spy)
    execute(client.engine, client.settings, cfg(client, end=START + timedelta(hours=2)))
    assert seen and all(a == replay_mod.AI_DISABLED for a in seen)


def test_no_lookahead(client):
    """Changing the data from 08:00 on changes no decision taken at or before 08:00."""
    c = cfg(client)
    before = execute(client.engine, client.settings, c)["decisions"]
    cut = AS_OF - timedelta(hours=4)
    repo = CandleRepository(client.engine)
    from sqlalchemy import delete

    from app.database.models import MarketCandle

    with client.engine.begin() as conn:  # stored final candles are never modified: replace them explicitly
        conn.execute(delete(MarketCandle).where(MarketCandle.open_time >= cut))
    for tf in (T.M5, T.M15, T.H1, T.H4):
        n = int((AS_OF - cut) / tf.delta)
        repo.save_candles(candles_from_closes([30000.0 - 200 * i for i in range(n)], tf, start=cut, symbol=SYM,
                                              spread=90.0))
    seed_open_interest(client.engine, [500.0] * 4, last_end=AS_OF)  # later open interest, a different story
    after = execute(client.engine, client.settings, c)["decisions"]
    shadows = [d for d in after if d["levels"] and d["levels"]["shadow"]]
    assert shadows and all(d["levels"]["side"] == {"up": "LONG", "down": "SHORT"}[d["signal"]["direction"]]
                           for d in shadows)  # counterfactual levels follow the raw direction
    assert any(d["levels"]["side"] == "SHORT" for d in shadows)
    early = [i for i, d in enumerate(before) if d["decision_time"] <= cut.isoformat()]
    assert early and all(before[i]["signal"] == after[i]["signal"] and before[i]["risk"] == after[i]["risk"]
                         for i in early)
    assert any(before[i]["signal"] != after[i]["signal"] for i in range(len(before)) if i not in early)


def test_production_tables_are_never_written(client):
    run(client.engine, client.settings, cfg(client), clock=Clock())
    with client.engine.connect() as conn:
        assert conn.scalar(select(func.count(Signal.id))) == 0
        assert conn.scalar(select(func.count(RiskAssessment.id))) == 0


def test_outcomes_use_final_candles_of_the_period_only(client):
    c = cfg(client, timeframes=["15m"], start=AS_OF - timedelta(hours=3), end=AS_OF - timedelta(hours=1))
    from sqlalchemy import delete

    from app.database.models import MarketCandle

    last = AS_OF - timedelta(hours=1, minutes=15)
    with client.engine.begin() as conn:
        conn.execute(delete(MarketCandle).where(MarketCandle.timeframe == "15m", MarketCandle.open_time == last))
    CandleRepository(client.engine).save_candles(candles_from_closes([60000.0], T.M15, start=last, symbol=SYM,
                                                                     final=False), include_provisional=True)
    bars = load_market(client.engine, c).bars[(SYM, "15m")]
    assert bars[-1].open_time == last - timedelta(minutes=15)  # the provisional bar is excluded
    assert all(b.end <= c.end for b in bars) and bars[0].open_time == c.start


def test_historical_funding_is_loaded_for_outcomes(client):
    from tests.test_derivatives_horizon_api import settled

    DerivativesRepository(client.engine).save([settled(AS_OF - timedelta(hours=8 * i), "0.0002") for i in range(4)])
    m = load_market(client.engine, cfg(client))
    events = m.funding[SYM].events
    # settlements at 12:00 (the end), 04:00 and 20:00 the day before fall in [start - 8 h, end + 8 h]
    assert [r for _, r in events] == [D("0.0002")] * 3 and events[-1][0] == AS_OF


# ------------------------------------------------------------------ storage, integrity, immutability


def test_a_stored_run_and_its_verification(client):
    report = run(client.engine, client.settings, cfg(client, in_sample_end=AS_OF - timedelta(hours=4),
                                                     walk_forward_days=1), clock=Clock())
    r = client.repo.get(report["id"])
    assert (r.status, r.decisions_count, r.run_hash) == ("completed", 10, report["run_hash"])
    assert r.rules_versions == {"signals": {"1H": "signal-rules-1"}, "risk": "risk-rules-1",
                                "engine": "backtest-engine-2"}
    assert set(r.result["scenarios"]) == {"optimistic", "base", "stress"}
    assert set(r.result["scenarios"]["base"]) == {"in_sample", "out_of_sample"} and r.result["walk_forward"]
    assert r.data_fingerprint["candles"][f"{SYM}/1h"]["rows"] > 0
    v = verify(client.repo, r)
    assert v["verified"] is True and v["differences"] == []
    base = r.result["scenarios"]["base"]["in_sample"]["metrics"]
    trades = [t.record for t in client.repo.trades(r.id, scenario="base", segment="in_sample")[0]]
    assert base["trades"] == len(trades) and D(base["net_profit"]) == sum((D(t["net_pnl"]) for t in trades), D(0))


def test_tampering_is_detected(client):
    rid = run(client.engine, client.settings, cfg(client), clock=Clock())["id"]

    def tamper(model, **values):
        with client.engine.begin() as conn:
            row_id = conn.scalar(select(model.id).where(model.run_id == rid).limit(1)) if model is not BacktestRun \
                else rid
            rec = conn.scalar(select(model.record).where(model.id == row_id)) if model is not BacktestRun else None
            if rec is not None:
                values = {"record": {**rec, **values}}
            conn.execute(update(model).where(model.id == row_id).values(**values))
        return verify(client.repo, client.repo.get(rid))

    v = tamper(BacktestDecision, segment_note="edited")
    assert v["run_hash_matches"] is False and v["verified"] is False
    with client.engine.begin() as conn:
        conn.execute(update(BacktestRun).where(BacktestRun.id == rid).values(config={"edited": True}))
    broken = verify(client.repo, client.repo.get(rid))
    assert broken["verified"] is False and "cannot be re-computed" in broken["reason"]  # reported, never a crash


def test_tampered_metrics_are_detected(client):
    rid = run(client.engine, client.settings, cfg(client), clock=Clock())["id"]
    r = client.repo.get(rid)
    result = json.loads(json.dumps(r.result))
    result["scenarios"]["base"]["in_sample"]["metrics"]["net_profit"] = "999999"
    with client.engine.begin() as conn:
        conn.execute(update(BacktestRun).where(BacktestRun.id == rid).values(result=result))
    v = verify(client.repo, client.repo.get(rid))
    assert v["metrics_match"] is False and "metrics:base/in_sample" in v["differences"] and not v["verified"]


def test_tampered_metrics_with_a_recomputed_hash_are_still_detected(client):
    """Even if someone rewrites the results AND recomputes the run hash, the metrics no longer follow from the
    stored trades."""
    from app.backtesting.service import _hash_payload, run_hash, stored_payload

    rid = run(client.engine, client.settings, cfg(client), clock=Clock())["id"]
    r = client.repo.get(rid)
    result = json.loads(json.dumps(r.result))
    result["scenarios"]["base"]["in_sample"]["metrics"]["win_rate"] = 0.99
    meta, decisions, trades = stored_payload(client.repo, r)
    with client.engine.begin() as conn:
        conn.execute(update(BacktestRun).where(BacktestRun.id == rid).values(
            result=result, run_hash=run_hash(_hash_payload(meta, decisions, trades, result))))
    v = verify(client.repo, client.repo.get(rid))
    assert v["run_hash_matches"] is True and v["metrics_match"] is False and v["verified"] is False


def test_completed_runs_are_immutable(client):
    rid = run(client.engine, client.settings, cfg(client), clock=Clock())["id"]
    with pytest.raises(RunNotRunning):
        client.repo.complete(rid, completed_at=NOW, decisions=[], trades=[], summary={}, result={}, run_hash="x",
                             data_fingerprint={})
    assert client.repo.abort(rid, status="failed", error="x", at=NOW) is False
    assert client.repo.get(rid).status == "completed"


def test_interrupted_and_failed_runs_store_no_results(client):
    calls = {"n": 0}

    def stop_after_three():
        calls["n"] += 1
        return calls["n"] > 3

    with pytest.raises(KeyboardInterrupt):
        run(client.engine, client.settings, cfg(client), clock=Clock(), should_stop=stop_after_three)
    with pytest.raises(ValueError, match="max_decisions"):
        run(client.engine, client.settings, cfg(client, max_decisions=3), clock=Clock())
    rows, _ = client.repo.runs()
    assert sorted(r.status for r in rows) == ["failed", "interrupted"] and all(r.result is None for r in rows)
    with client.engine.connect() as conn:
        assert conn.scalar(select(func.count(BacktestDecision.id))) == 0


def test_dry_run_stores_nothing(client):
    out = run(client.engine, client.settings, cfg(client), clock=Clock(), dry_run=True)
    assert out["id"] is None and out["decisions"] == 10 and client.repo.runs()[1] == 0


def test_replay_verification(client):
    rid = run(client.engine, client.settings, cfg(client), clock=Clock())["id"]
    r = client.repo.get(rid)
    assert verify_replay(client.engine, client.settings, r, now=NOW)["verified"] is True
    from sqlalchemy import delete

    from app.database.models import MarketCandle

    with client.engine.begin() as conn:  # the stored data of the period changes after the run
        conn.execute(delete(MarketCandle).where(MarketCandle.timeframe == "1h",
                                                MarketCandle.open_time == START + timedelta(hours=3)))
    again = verify_replay(client.engine, client.settings, r, now=NOW)
    assert again["data_unchanged"] is False and again["verified"] is None and "changed" in again["reason"]


def test_out_of_sample_never_reaches_back(client):
    """In-sample results with a later out-of-sample period are identical to a run that stops where it starts."""
    split, start = AS_OF - timedelta(hours=3), AS_OF - timedelta(hours=6)
    with_oos = execute(client.engine, client.settings, cfg(client, timeframes=["15m"], start=start,
                                                           in_sample_end=split))
    alone = execute(client.engine, client.settings, cfg(client, timeframes=["15m"], start=start, end=split))
    a = [t for t in with_oos["trades"] if t["segment"] == "in_sample"]
    b = [t for t in alone["trades"] if t["segment"] == "in_sample"]
    assert a == b and len(a) > 0
    for name in ("base", "stress"):
        assert with_oos["result"]["scenarios"][name]["in_sample"]["metrics"] == \
            alone["result"]["scenarios"][name]["in_sample"]["metrics"]


def test_several_symbols_share_one_account(client):
    seed_candles(client.engine, 6.0, intraday=True, slopes={T.M5: 3.0, T.M15: 6.0}, symbol=ETH)
    seed_open_interest(client.engine, RISING_OI, symbol=ETH)
    out = execute(client.engine, client.settings, cfg(client, symbols=[SYM, ETH], timeframes=["1H", "15m"],
                                                      start=AS_OF - timedelta(hours=4)))
    trades = [t for t in out["trades"] if t["scenario"] == "base"]
    assert {t["symbol"] for t in trades} == {SYM, ETH}
    assert any(D(t["sizing"]["open_risk_at_decision"]) > 0 for t in trades)  # concurrent positions shared the budget
    skipped = out["result"]["scenarios"]["base"]["in_sample"]["skipped"]
    assert {s["reason"] for s in skipped} <= {"position_open_on_symbol", "max_concurrent_positions"}


# ------------------------------------------------------------------ API and CLI


def produce(c):
    """Two 15m runs (synthetic 15m bars have a usable ATR; synthetic 1H bars are too narrow for any stop)."""
    kw = {"timeframes": ["15m"], "start": AS_OF - timedelta(hours=5), "in_sample_end": AS_OF - timedelta(hours=2)}
    a = run(c.engine, c.settings, cfg(c, **kw), clock=Clock())["id"]
    b = run(c.engine, c.settings, cfg(c, **kw, risk_percent="0.25"), clock=Clock())["id"]
    return a, b


def test_api(client):
    a, b = produce(client)
    runs = get(client, "/backtests/runs")
    assert [x["id"] for x in runs["runs"]] == [b, a] and "does not guarantee" in runs["disclaimer"]
    one = get(client, f"/backtests/runs/{a}")["run"]
    assert one["config"]["risk_percent"] == "0.5" and one["limitations"]
    m = get(client, f"/backtests/runs/{a}/metrics")
    assert (m["scenario"], m["segment"]) == ("base", "out_of_sample") and "win_rate_ci95" in m["metrics"]
    assert m["independent_out_of_sample"] is False and "NOT an independent" in m["segment_label"]  # Stage 14.1
    assert get(client, f"/backtests/runs/{a}/metrics", scenario="stress", segment="in_sample")["scenario_costs"][
        "taker_fee_bps"] == 10.0
    tr = get(client, f"/backtests/runs/{a}/trades", segment="in_sample")
    assert tr["total"] == len(tr["trades"]) > 0 and tr["trades"][0]["legs"]
    assert get(client, f"/backtests/runs/{a}/decisions", limit=3)["count"] == 3
    eq = get(client, f"/backtests/runs/{a}/equity", segment="in_sample")
    assert eq["curve"][0]["event"] == "start" and eq["drawdown"]
    an = get(client, f"/backtests/runs/{a}/analysis")
    assert "rules" in an["rule_analysis"] and an["threshold_sweep"]
    cmp = get(client, "/backtests/compare", ids=f"{a},{b}", segment="in_sample")
    assert [x["id"] for x in cmp["runs"]] == [a, b] and cmp["notes"]
    assert get(client, f"/backtests/runs/{a}/verify")["verified"] is True
    assert get(client, "/backtests/config")["cost_scenarios"]["base"]["taker_fee_bps"] == 5.0


@pytest.mark.parametrize("path,params,status,category", [
    ("/backtests/runs/999", {}, 404, "not_found"),
    ("/backtests/runs/1/metrics", {"scenario": "dream"}, 422, "invalid_parameter"),
    ("/backtests/runs/1/metrics", {"segment": "future"}, 422, "invalid_parameter"),
    ("/backtests/runs", {"status": "sold"}, 422, "invalid_parameter"),
    ("/backtests/compare", {"ids": "1"}, 422, "invalid_parameter"),
    ("/backtests/compare", {"ids": "1,x"}, 422, "invalid_parameter"),
    ("/backtests/compare", {"ids": "1,999"}, 404, "not_found"),
])
def test_api_errors(client, path, params, status, category):
    run(client.engine, client.settings, cfg(client), clock=Clock())
    assert get(client, path, status, **params)["error"]["category"] == category


def test_unfinished_runs_have_no_results(client):
    with pytest.raises(KeyboardInterrupt):
        run(client.engine, client.settings, cfg(client), clock=Clock(), should_stop=lambda: True)
    rid = client.repo.runs()[0][0].id
    assert get(client, f"/backtests/runs/{rid}/metrics", 409)["error"]["category"] == "not_completed"
    assert get(client, f"/backtests/runs/{rid}/verify")["verified"] is None


def test_the_backtest_api_is_read_only():
    paths = app.openapi()["paths"]
    bt = {p: set(ops) for p, ops in paths.items() if p.startswith("/backtests")}
    assert len(bt) == 10 and all(ops == {"get"} for ops in bt.values())
    assert not any("order" in p or "trade/" in p for p in paths)


def test_cli_equals_the_api(client, capsys):
    a, b = produce(client)
    cases = [(["list"], ("/backtests/runs", {})), (["show", str(a)], (f"/backtests/runs/{a}", {})),
             (["metrics", str(a), "--segment", "in_sample"], (f"/backtests/runs/{a}/metrics", {"segment": "in_sample"})),
             (["trades", str(a), "--scenario", "stress", "--segment", "in_sample"],
              (f"/backtests/runs/{a}/trades", {"scenario": "stress", "segment": "in_sample"})),
             (["decisions", str(a), "--rows", "5"], (f"/backtests/runs/{a}/decisions", {"limit": 5})),
             (["equity", str(a), "--segment", "in_sample"], (f"/backtests/runs/{a}/equity", {"segment": "in_sample"})),
             (["analysis", str(a)], (f"/backtests/runs/{a}/analysis", {})),
             (["compare", str(a), str(b), "--segment", "in_sample"],
              ("/backtests/compare", {"ids": f"{a},{b}", "segment": "in_sample"})),
             (["verify", str(a)], (f"/backtests/runs/{a}/verify", {})), (["config"], ("/backtests/config", {}))]
    for argv, (path, params) in cases:
        code = cli.main(argv, engine=client.engine)
        out = capsys.readouterr().out
        assert code == 0 and json.loads(out) == get(client, path, **params), argv


def test_cli_run(client, capsys):
    argv = ["run", "--symbols", SYM, "--timeframes", "1h", "--start", START.isoformat(), "--end", AS_OF.isoformat(),
            "--instrument", f"{SYM}=0.01,0.01,0.01,0.1", "--instrument-source", "test fixture (hypothetical)",
            "--costs", '{"base": {"slippage_bps": 4}}', "--dry-run"]
    code = cli.main(argv, engine=client.engine, clock=Clock(NOW))
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert code == 0 and report["dry_run"] and report["decisions"] == 10 and "replay 10/10" in out.err
    assert report["config"]["instruments"][SYM]["lot_size"] == "0.01"
    assert report["config"]["scenarios"]["base"]["slippage_bps"] == 4
    assert cli.main(["verify", "999"], engine=client.engine) == 2
    for bad in (["run", "--symbols", SYM, "--timeframes", "30m", "--start", START.isoformat(), "--end",
                 AS_OF.isoformat()],
                ["run", "--symbols", SYM, "--timeframes", "1h", "--start", AS_OF.isoformat(), "--end",
                 START.isoformat()]):
        assert cli.main(bad, engine=client.engine, clock=Clock(NOW)) == 2


def test_cli_interrupt(client, capsys, monkeypatch):
    from app.backtesting import service

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(service, "execute", interrupted)
    argv = ["run", "--symbols", SYM, "--timeframes", "1h", "--start", START.isoformat(), "--end", AS_OF.isoformat(),
            "--fractional-units"]
    assert cli.main(argv, engine=client.engine, clock=Clock(NOW)) == 130
    assert "interrupted" in capsys.readouterr().err
    assert client.repo.runs()[0][0].status == "interrupted"


def test_cli_verify_failure_exit_code(client):
    rid = run(client.engine, client.settings, cfg(client), clock=Clock())["id"]
    with client.engine.begin() as conn:
        conn.execute(update(BacktestTrade).where(BacktestTrade.run_id == rid).values(record={"edited": True}))
        conn.execute(update(BacktestRun).where(BacktestRun.id == rid).values(run_hash="0" * 64))
    assert cli.main(["verify", str(rid)], engine=client.engine) == 1


# ------------------------------------------------------------------ migration


def test_migration_0011_upgrade_and_downgrade(tmp_path):
    from pathlib import Path

    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command

    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    c = Config(str(root / "alembic.ini"))
    c.set_main_option("script_location", str(root / "alembic"))
    c.attributes["sqlalchemy_url"] = url
    command.upgrade(c, "0010")
    before = set(inspect(create_engine(url)).get_table_names())
    command.upgrade(c, "0011")
    after = set(inspect(create_engine(url)).get_table_names())
    assert after - before == {"backtest_runs", "backtest_decisions", "backtest_trades"}
    command.downgrade(c, "0010")
    assert set(inspect(create_engine(url)).get_table_names()) == before
