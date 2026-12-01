"""Stage 12.5: risk assessments of STORED signals through the real repositories (synthetic candles and open interest,
recorded macro calendar and news) - assessment, storage, the untouched signal, point-in-time reads, verification and
tamper detection, historical immutability, the read-only API, CLI parity, the migration, and the unchanged Stage 11 /
12 endpoints. Account numbers are HYPOTHETICAL test inputs. No network."""

import json
from datetime import timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import app.risk.__main__ as cli
import app.risk.api as risk_api
import app.signals.api as signals_api
from app.database import get_engine
from app.database.models import RiskAssessment, Signal
from app.main import app
from app.market_data.timeframes import Timeframe as T
from app.risk.inputs import InputError, account_inputs, instrument_inputs
from app.risk.repository import RiskRepository
from app.risk.service import InvalidRequest, assess, verify
from app.signals.repository import SignalRepository
from app.signals.service import generate
from app.signals.service import verify as verify_signal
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

LATER = AS_OF + timedelta(hours=3)
ASSESS_AT = AS_OF + timedelta(minutes=2)
ACCOUNT = {"equity": "10000", "risk_percent": "0.5", "leverage": "2"}  # hypothetical
INSTRUMENT = {"contract_value": "0.01", "lot_size": "0.01", "min_size": "0.01", "tick_size": "0.1"}  # hypothetical


class Clock:
    def __init__(self, start=AS_OF + timedelta(seconds=30)):
        self.now = start

    def __call__(self):
        value = self.now
        self.now += timedelta(seconds=1)
        return value


@pytest.fixture
def client(engine, monkeypatch):
    s = settings()
    for module in (risk_api, signals_api, cli):
        monkeypatch.setattr(module, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.settings, c.repo = engine, s, RiskRepository(engine)
    yield c
    app.dependency_overrides.clear()


def seed(c, slope=6.0, slopes=None, symbol=SYM):
    seed_candles(c.engine, slope, intraday=True, slopes=slopes or {T.M5: 3.0, T.M15: 6.0}, symbol=symbol)
    seed_open_interest(c.engine, RISING_OI, symbol=symbol)
    seed_macro(c.engine, c.settings)
    seed_news(c.engine, c.settings)


def signals(c, timeframes=("5m", "15m", "1H"), as_of=AS_OF, symbol=SYM):
    ids = {}
    for i, tf in enumerate(timeframes):
        rep = generate(c.engine, c.settings, symbols=[symbol], timeframe=tf, as_of=as_of,
                       clock=Clock(as_of + timedelta(seconds=10 + i)))
        ids[tf] = rep["signals"][0]["id"]
    return ids


def run(c, ids, *, as_of=ASSESS_AT, account=None, instrument=None, dry_run=False, s=None):
    return assess(c.engine, s or c.settings, signal_ids=list(ids), as_of=as_of,
                  account=account_inputs(**account) if account else None,
                  instrument=instrument_inputs(**instrument) if instrument else None,
                  clock=Clock(as_of + timedelta(seconds=5)), dry_run=dry_run)


def get(c, path, status=200, **params):
    r = c.get(path, params=params)
    assert r.status_code == status, r.text
    return r.json()


def iso(t):
    return t.isoformat()


def signal_state(c, signal_id):
    row = SignalRepository(c.engine).get(signal_id, as_of=LATER)
    return {k: getattr(row, k) for k in ("decision", "score", "quality", "input_hash", "inputs", "params", "result",
                                         "created_at", "rules_version")}


# ------------------------------------------------------------------ assessment and storage


def test_assessments_of_stored_signals(client):
    seed(client)
    ids = signals(client)
    before = {tf: signal_state(client, i) for tf, i in ids.items()}
    report = run(client, ids.values(), account=ACCOUNT, instrument=INSTRUMENT)
    by_tf = {a["timeframe"]: a for a in report["assessments"]}
    assert by_tf["5m"]["decision"] == "APPROVED" and by_tf["15m"]["decision"] == "APPROVED"
    assert by_tf["1H"]["decision"] == "REJECTED"  # synthetic 1h bars are narrow: the ATR stop is inside the noise
    assert by_tf["1H"]["block_reasons"][0] == "stop_distance_too_small"
    for tf, a in by_tf.items():
        row = client.repo.get(a["id"], as_of=LATER)
        r = row.result
        assert (row.signal_id, row.timeframe, row.rules_version, row.as_of) == (ids[tf], tf, "risk-rules-1", ASSESS_AT)
        assert row.signal_decision == "LONG" and row.direction == "LONG" and row.signal_as_of == AS_OF
        assert row.stop_loss == D(r["stop"]["price"]) and row.entry_reference == D(r["entry_reference"])
        assert row.take_profits == [{k: t[k] for k in ("name", "ratio", "price", "reward_risk",
                                                        "reward_risk_after_fees")} for t in r["take_profits"]]
        assert row.sizing_inputs["account"]["equity"] == "10000" and row.block_reasons == r["block_reasons"]
        assert verify(row)["verified"] is True
    five = client.repo.get(by_tf["5m"]["id"], as_of=LATER)
    assert five.stop_loss < five.entry_reference and all(D(t["price"]) > five.entry_reference
                                                          for t in five.take_profits)
    assert five.quantity == D(five.sizing["quantity_base"]) and five.leverage == D(2)
    assert five.margin_estimate == D(five.sizing["margin_estimate"]) and five.notional == D(five.sizing["notional"])
    assert D(five.sizing["contracts"]) % D("0.01") == 0  # rounded to the lot size
    rejected = client.repo.get(by_tf["1H"]["id"], as_of=LATER)
    assert rejected.quantity is None and rejected.sizing["status"] == "not_computed"
    # the signals were never modified and still verify
    assert {tf: signal_state(client, i) for tf, i in ids.items()} == before
    assert all(verify_signal(SignalRepository(client.engine).get(i, as_of=LATER))["verified"] for i in ids.values())


def test_short_signals_get_stops_above_the_entry(client):
    seed(client, -6.0, slopes={T.M5: -3.0, T.M15: -6.0})
    ids = signals(client, ("5m", "15m"))
    for sid in ids.values():
        assert SignalRepository(client.engine).get(sid, as_of=LATER).decision == "SHORT"
    for item in run(client, ids.values(), account=ACCOUNT)["assessments"]:
        a = client.repo.get(item["id"], as_of=LATER)
        assert (a.signal_decision, a.direction, a.block_reasons) == ("SHORT", "SHORT", [])
        # the steep synthetic 15m fall puts its ATR in the top 20 %: a high-volatility caution halves the risk
        assert a.decision == ("REDUCED" if a.result["cautions"] else "APPROVED")
        assert [c["code"] for c in a.result["cautions"]] == (["high_volatility"] if a.timeframe == "15m" else [])
        assert a.stop_loss > a.entry_reference and all(D(t["price"]) < a.entry_reference for t in a.take_profits)
        assert a.quantity > 0 and verify(a)["verified"] is True


def test_a_no_trade_signal_is_passed_through(client):
    seed(client, 6.0, slopes={T.M5: -3.0, T.M15: -6.0})  # short timeframes against both broader trends
    sid = signals(client, ("5m",))["5m"]
    assert SignalRepository(client.engine).get(sid, as_of=LATER).decision == "NO_TRADE"
    a = client.repo.get(run(client, [sid])["assessments"][0]["id"], as_of=LATER)
    assert (a.decision, a.direction, a.stop_loss, a.block_reasons) == ("NO_TRADE", None, None, ["signal_no_trade"])
    assert verify(a)["verified"] is True


def test_dry_run_stores_nothing(client):
    seed(client)
    ids = signals(client, ("5m",))
    report = run(client, ids.values(), account=ACCOUNT, dry_run=True)
    assert report["assessments"][0]["id"] is None and client.repo.count() == 0
    assert report["assessments"][0]["result"]["sizing"]["status"] == "ok"
    assert report["assessments"][0]["inputs"]["account"]["equity"] == "10000"


def test_missing_account_inputs_store_no_account(client):
    seed(client)
    ids = signals(client, ("5m",))
    a = client.repo.get(run(client, ids.values())["assessments"][0]["id"], as_of=LATER)
    assert a.sizing_inputs is None and a.inputs["account"] is None and a.quantity is None
    from sqlalchemy import func, select

    with client.engine.connect() as conn:  # a real SQL NULL, not a JSON 'null' that IS NOT NULL would count
        assert conn.scalar(select(func.count(RiskAssessment.id)).where(RiskAssessment.sizing_inputs.is_not(None))) == 0
    assert a.sizing["status"] == "unavailable" and a.sizing["missing_inputs"] == ["account_equity", "risk_percent"]


def test_invalid_requests(client):
    seed(client)
    ids = signals(client, ("5m",))
    for bad in ({"signal_ids": []}, {"signal_ids": [0]}, {"signal_ids": [999]}):
        with pytest.raises(InvalidRequest):
            assess(client.engine, client.settings, as_of=ASSESS_AT, clock=Clock(ASSESS_AT), **bad)
    with pytest.raises(InvalidRequest, match="future"):
        assess(client.engine, client.settings, signal_ids=list(ids.values()), as_of=LATER, clock=Clock(ASSESS_AT))
    for bad in ({"equity": "-1"}, {"equity": "abc"}, {"risk_percent": "1e999"}, {"leverage": "0.5"},
                {"equity": "1.123456789"}):
        with pytest.raises(InputError):
            account_inputs(**bad)
    for bad in ({"contract_value": "0"}, {"lot_size": "0.0000000001"}, {"tick_size": "x"}):
        with pytest.raises(InputError):
            instrument_inputs(**bad)
    with pytest.raises(InputError):
        instrument_inputs(margin_mode="cross")


# ------------------------------------------------------------------ point in time


def test_point_in_time(client):
    seed(client)
    ids = signals(client, ("5m",))
    with pytest.raises(InvalidRequest, match="no such signal"):  # created at AS_OF + 10 s: unknown before
        run(client, ids.values(), as_of=AS_OF + timedelta(seconds=5))
    before = run(client, ids.values(), dry_run=True)["assessments"][0]
    from app.market_data.repository import CandleRepository
    from tests.ta_helpers import candles_from_closes

    CandleRepository(client.engine).save_candles(candles_from_closes(  # a crash AFTER the assessment time
        [40000.0 - 100 * i for i in range(6)], T.M5, start=ASSESS_AT + timedelta(minutes=3), symbol=SYM, spread=90.0))
    after = run(client, ids.values(), dry_run=True)["assessments"][0]
    assert after["result"] == before["result"] and after["inputs"] == before["inputs"]
    assert before["inputs"]["market"]["last_close_time"] < iso(ASSESS_AT)  # closed candles only


def test_a_candle_opening_at_the_assessment_time_is_never_read(client):
    """Not even counted: the snapshot is the same before and after the forming 12:05 candle is stored."""
    seed(client)
    ids = signals(client, ("5m",))
    at = AS_OF + timedelta(minutes=5)  # on the 5m grid; the signal is exactly one bar old (allowed)
    before = run(client, ids.values(), as_of=at, dry_run=True)["assessments"][0]
    from app.market_data.repository import CandleRepository
    from tests.ta_helpers import candles_from_closes

    # stored as FINAL although it closes only at 12:10 (a bad source or clock): Stage 5 would count it as excluded
    CandleRepository(client.engine).save_candles(candles_from_closes([61000.0], T.M5, start=at, symbol=SYM, spread=90.0))
    after = run(client, ids.values(), as_of=at, dry_run=True)["assessments"][0]
    assert after["inputs"] == before["inputs"] and before["inputs"]["market"]["data_quality"]["unclosed_excluded"] == 0
    assert before["decision"] in ("APPROVED", "REDUCED")


def test_stale_signals_and_stale_market_data_are_rejected(client):
    seed(client)
    ids = signals(client, ("5m",))
    late = AS_OF + timedelta(minutes=11)
    a = run(client, ids.values(), as_of=late, dry_run=True)["assessments"][0]
    assert a["decision"] == "REJECTED" and {"signal_stale", "market_data_stale"} <= set(a["block_reasons"])


def test_assessments_are_read_by_knowledge_time(client):
    seed(client)
    ids = signals(client, ("5m",))
    aid = run(client, ids.values())["assessments"][0]["id"]
    created = client.repo.get(aid, as_of=LATER).created_at
    assert client.repo.get(aid, as_of=created - timedelta(seconds=1)) is None
    assert get(client, f"/risk/assessments/{aid}", 404, as_of=iso(created - timedelta(seconds=1)))["error"][
        "category"] == "not_found"
    assert get(client, f"/risk/signals/{ids['5m']}", as_of=iso(created - timedelta(seconds=1)))["count"] == 0


# ------------------------------------------------------------------ verification and immutability


def tamper(c, aid, **values):
    with c.engine.begin() as conn:
        conn.execute(update(RiskAssessment).where(RiskAssessment.id == aid).values(**values))
    return verify(c.repo.get(aid, as_of=LATER))


def test_verification_detects_tampering(client):
    seed(client)
    ids = signals(client, ("5m",))
    aid = run(client, ids.values(), account=ACCOUNT)["assessments"][0]["id"]
    a = client.repo.get(aid, as_of=LATER)
    inputs = json.loads(json.dumps(a.inputs))
    inputs["market"]["entry_reference"] = "1"
    v = tamper(client, aid, inputs=inputs)
    assert v["input_hash_matches"] is False and v["verified"] is False
    tamper(client, aid, inputs=a.inputs)
    result = {**a.result, "decision": "APPROVED", "suitability": 0.1}
    v = tamper(client, aid, result=result)
    assert v["result_matches"] is False and "suitability" in v["differences"] and v["verified"] is False
    tamper(client, aid, result=a.result)
    v = tamper(client, aid, stop_loss=D(1))
    assert v["columns_match"] is False and "column:stop_loss" in v["differences"] and v["verified"] is False
    tamper(client, aid, stop_loss=a.stop_loss)
    params = dict(a.params)
    del params["max_leverage"]  # a missing parameter is never filled by a default
    v = tamper(client, aid, params=params)
    assert v["verified"] is False and "cannot be re-computed" in v["reason"]
    tamper(client, aid, params=a.params)
    assert verify(client.repo.get(aid, as_of=LATER))["verified"] is True
    v = tamper(client, aid, rules_version="risk-rules-0")
    assert v["verified"] is None and "not available" in v["reason"]


def test_stored_assessments_survive_rule_changes(client):
    seed(client)
    ids = signals(client, ("5m",))
    old = client.repo.get(run(client, ids.values())["assessments"][0]["id"], as_of=LATER)
    wider = settings(risk_stop_atr_multiple={"5m": 2.5})
    new = client.repo.get(run(client, ids.values(), s=wider)["assessments"][0]["id"], as_of=LATER)
    assert new.stop_loss < old.stop_loss and new.params["stop_atr_multiple"]["5m"] == 2.5
    assert verify(old)["verified"] is True and verify(new)["verified"] is True  # each with its own parameters
    assert client.repo.get(old.id, as_of=LATER).result == old.result


def test_the_signal_row_is_referenced_not_modified(client):
    seed(client)
    ids = signals(client, ("5m",))
    first = run(client, ids.values())["assessments"][0]["id"]
    second = run(client, ids.values(), as_of=ASSESS_AT + timedelta(seconds=30), account=ACCOUNT)["assessments"][0]["id"]
    rows = client.repo.for_signal(ids["5m"], as_of=LATER)
    assert [r.id for r in rows] == [second, first]  # newest assessment first
    with client.engine.connect() as conn:
        from sqlalchemy import func, select

        assert conn.scalar(select(func.count(Signal.id))) == 1


# ------------------------------------------------------------------ API


def produce(c):
    seed(c)
    ids = signals(c)
    run(c, [ids["5m"]], account=ACCOUNT, instrument=INSTRUMENT)
    run(c, [ids["15m"], ids["1H"]], as_of=ASSESS_AT + timedelta(seconds=30))
    return ids


def test_api(client):
    ids = produce(client)
    a = iso(LATER)
    latest = get(client, "/risk/assessments/latest", as_of=a)
    assert {(x["timeframe"], x["decision"]) for x in latest["assessments"]} == {("5m", "APPROVED"), ("15m", "APPROVED"),
                                                                                ("1H", "REJECTED")}
    assert [x["timeframe"] for x in get(client, "/risk/assessments/latest", as_of=a, timeframe="1h")["assessments"]] \
        == ["1H"]
    hist = get(client, "/risk/assessments/history", symbol=SYM, as_of=a, decision="REJECTED")
    assert hist["total_matching"] == 1 and hist["assessments"][0]["block_reasons"][0] == "stop_distance_too_small"
    for_signal = get(client, f"/risk/signals/{ids['5m']}", as_of=a)
    assert for_signal["count"] == 1 and for_signal["assessments"][0]["sizing_status"] == "ok"
    aid = for_signal["assessments"][0]["id"]
    one = get(client, f"/risk/assessments/{aid}", as_of=a)["assessment"]
    assert one["verifiable"] and one["inputs"]["signal"]["id"] == ids["5m"] and one["sizing_inputs"]["instrument"][
        "lot_size"] == "0.01"
    exp = get(client, f"/risk/assessments/{aid}/explanation", as_of=a)
    assert exp["stop"]["method"] in ("atr", "structure") and exp["explanation"]["steps"][0].startswith("entry reference")
    assert "not a guaranteed maximum loss" in exp["not_a_guarantee"] and exp["execution_costs"]["slippage"].startswith(
        "not measured")
    assert get(client, f"/risk/assessments/{aid}/verify", as_of=a)["verified"] is True
    rules = get(client, "/risk/rules", timeframe="4h")
    assert rules["rules_version"] == "risk-rules-1" and rules["timeframe"]["params"]["stop_atr_multiple"] == 1.5
    assert rules["account_preferences"]["risk_percent"] is None and "risk-rules-1" in rules["verifiable_rules_versions"]


@pytest.mark.parametrize("path,params,status,category", [
    ("/risk/assessments/latest", {"timeframe": "30m"}, 422, "invalid_timeframe"),
    ("/risk/assessments/history", {"symbol": SYM, "decision": "MAYBE"}, 422, "invalid_parameter"),
    ("/risk/assessments/history", {"symbol": "BTCUSDT"}, 422, "invalid_symbol"),
    ("/risk/assessments/history", {"symbol": SYM, "start": "2026-11-20T00:00:00"}, 422, "invalid_parameter"),
    ("/risk/rules", {"timeframe": "1M"}, 422, "invalid_timeframe"),
    ("/risk/assessments/999", {}, 404, "not_found"),
    ("/risk/assessments/latest", {"as_of": "2999-01-01T00:00:00Z"}, 422, "invalid_as_of"),
])
def test_api_errors(client, path, params, status, category):
    assert get(client, path, status, **params)["error"]["category"] == category


def test_the_risk_api_is_read_only():
    paths = app.openapi()["paths"]
    risk = {p: set(ops) for p, ops in paths.items() if p.startswith("/risk")}
    assert len(risk) == 7 and all(ops == {"get"} for ops in risk.values())
    text = " ".join(paths).lower()
    assert "order" not in text and "trade/" not in text and "position" not in text


def test_no_database(monkeypatch):
    app.dependency_overrides[get_engine] = lambda: None
    try:
        r = TestClient(app).get("/risk/assessments/latest")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"


# ------------------------------------------------------------------ CLI


def test_cli_equals_the_api(client, capsys):
    ids = produce(client)
    a = iso(LATER)
    aid = client.repo.for_signal(ids["5m"], as_of=LATER)[0].id
    cases = [(["latest", "--as-of", a], ("/risk/assessments/latest", {"as_of": a})),
             (["latest", "--timeframe", "15m", "--as-of", a], ("/risk/assessments/latest", {"timeframe": "15m",
                                                                                             "as_of": a})),
             (["history", "--symbol", SYM, "--decision", "APPROVED", "--as-of", a],
              ("/risk/assessments/history", {"symbol": SYM, "decision": "APPROVED", "as_of": a})),
             (["for-signal", str(ids["5m"]), "--as-of", a], (f"/risk/signals/{ids['5m']}", {"as_of": a})),
             (["show", str(aid), "--as-of", a], (f"/risk/assessments/{aid}", {"as_of": a})),
             (["explain", str(aid), "--as-of", a], (f"/risk/assessments/{aid}/explanation", {"as_of": a})),
             (["verify", str(aid), "--as-of", a], (f"/risk/assessments/{aid}/verify", {"as_of": a})),
             (["rules"], ("/risk/rules", {})), (["rules", "--timeframe", "5m"], ("/risk/rules", {"timeframe": "5m"}))]
    for argv, (path, params) in cases:
        code = cli.main(argv, engine=client.engine)
        out = capsys.readouterr().out
        assert code == 0 and json.loads(out) == get(client, path, **params), argv


def test_cli_assess(client, capsys, monkeypatch):
    seed(client)
    ids = signals(client, ("5m",))
    argv = ["assess", str(ids["5m"]), "--as-of", iso(ASSESS_AT), "--equity", "10000", "--risk-percent", "0.5",
            "--contract-value", "0.01", "--lot-size", "0.01", "--tick-size", "0.1"]
    code = cli.main(argv, engine=client.engine, clock=Clock(ASSESS_AT + timedelta(seconds=5)))
    report = json.loads(capsys.readouterr().out)
    a = report["assessments"][0]
    assert code == 0 and a["decision"] == "APPROVED" and a["sizing_status"] == "ok" and a["id"] is not None
    row = client.repo.get(a["id"], as_of=LATER)
    assert row.sizing_inputs["account"]["sources"] == {"equity": "command line", "risk_percent": "command line"}
    # the configured preferences fill risk % / leverage only when an equity is given
    pref = settings(risk_account_risk_percent=0.25, risk_account_leverage=2)
    monkeypatch.setattr(cli, "get_settings", lambda: pref)
    code = cli.main(["assess", str(ids["5m"]), "--as-of", iso(ASSESS_AT), "--equity", "5000", "--dry-run"],
                    engine=client.engine, clock=Clock(ASSESS_AT + timedelta(seconds=9)))
    dry = json.loads(capsys.readouterr().out)["assessments"][0]
    assert code == 0 and dry["inputs"]["account"]["risk_percent"] == "0.25" and dry["inputs"]["account"][
        "sources"]["leverage"] == "AFA_RISK_ACCOUNT_LEVERAGE"
    code = cli.main(["assess", str(ids["5m"]), "--as-of", iso(ASSESS_AT), "--dry-run"], engine=client.engine,
                    clock=Clock(ASSESS_AT + timedelta(seconds=9)))
    assert code == 0 and json.loads(capsys.readouterr().out)["assessments"][0]["inputs"]["account"] is None


@pytest.mark.parametrize("argv", [["assess", "1", "--equity", "-5"], ["assess", "1", "--lot-size", "0"],
                                  ["assess", "999"], ["history", "--symbol", "BTCUSDT"], ["show", "999"],
                                  ["latest", "--as-of", "2999-01-01T00:00:00Z"]])
def test_cli_errors(client, capsys, argv):
    seed(client)
    signals(client, ("5m",))
    assert cli.main(argv, engine=client.engine, clock=Clock(ASSESS_AT)) == 2


def test_cli_verify_exit_code(client, capsys):
    seed(client)
    ids = signals(client, ("5m",))
    aid = run(client, ids.values())["assessments"][0]["id"]
    tamper(client, aid, stop_loss=D(1))
    assert cli.main(["verify", str(aid), "--as-of", iso(LATER)], engine=client.engine) == 1


# ------------------------------------------------------------------ Stage 11 / 12 unchanged


def test_signal_endpoints_are_unchanged_by_assessments(client):
    seed(client)
    ids = signals(client)
    a = iso(LATER)
    before = {i: (get(client, f"/signals/{i}", as_of=a), get(client, f"/signals/{i}/verify", as_of=a))
              for i in ids.values()}
    latest = get(client, "/signals/latest", as_of=a)
    run(client, ids.values(), account=ACCOUNT)
    assert {i: (get(client, f"/signals/{i}", as_of=a), get(client, f"/signals/{i}/verify", as_of=a))
            for i in ids.values()} == before
    assert get(client, "/signals/latest", as_of=a) == latest
    assert get(client, "/signals/rules")["rules_version"] == "signal-rules-1"


# ------------------------------------------------------------------ migration


def test_migration_0010_upgrade_and_downgrade(tmp_path):
    from pathlib import Path

    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from alembic import command

    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    cfg.attributes["sqlalchemy_url"] = url
    command.upgrade(cfg, "0009")
    before = set(inspect(create_engine(url)).get_table_names())
    command.upgrade(cfg, "0010")
    insp = inspect(create_engine(url))
    assert set(insp.get_table_names()) - before == {"risk_assessments"}
    assert {c["name"] for c in insp.get_columns("risk_assessments")} == set(RiskAssessment.__table__.columns.keys())
    assert insp.get_foreign_keys("risk_assessments")[0]["referred_table"] == "signals"
    command.downgrade(cfg, "0009")
    assert set(inspect(create_engine(url)).get_table_names()) == before
