"""Stage 11: signal generation from data saved through the real repositories (SYNTHETIC candles and open interest,
REAL recorded macro calendar and news), point-in-time inputs (no look-ahead), stale data, event risk, the AI caution,
storage, verification and tamper detection, the read-only /signals API, CLI parity and exit codes, and the untouched
Stage 7.5 - 10 contracts. No network."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, update
from sqlalchemy.pool import StaticPool

import app.signals.__main__ as cli
import app.signals.api as signals_api
from app.database import get_engine
from app.database.models import Signal
from app.derivatives.alignment import OVERVIEW_KEYS
from app.main import app
from app.signals.repository import SignalRepository
from app.signals.service import generate, verify
from tests.signals_helpers import (
    AS_OF,
    RISING_OI,
    SYM,
    seed_candles,
    seed_market,
    seed_open_interest,
    settings,
)

SIGNAL_ROUTES = {"/signals/latest", "/signals/history", "/signals/rules", "/signals/{signal_id}",
                 "/signals/{signal_id}/explanation", "/signals/{signal_id}/verify"}
CREATED = AS_OF + timedelta(minutes=5)
LATER = AS_OF + timedelta(hours=2)


class Clock:
    def __init__(self, start=CREATED):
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


def run(c, symbols=(SYM,), as_of=AS_OF, clock=None, dry_run=False, timeframe="1H", s=None):
    return generate(c.engine, s or c.settings, symbols=list(symbols), timeframe=timeframe, as_of=as_of,
                    clock=clock or Clock(), dry_run=dry_run)


def get(c, path, **params):
    r = c.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def iso(t):
    return t.isoformat()


# ------------------------------------------------------------------ generation from stored data


def test_long_and_short_from_stored_data(client):
    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    seed_candles(client.engine, -3.0, symbol="ETH-USDT-SWAP")
    seed_open_interest(client.engine, RISING_OI, symbol="ETH-USDT-SWAP")
    report = run(client, symbols=(SYM, "ETH-USDT-SWAP"))
    by = {s["symbol"]: s for s in report["signals"]}
    assert (by[SYM]["decision"], by[SYM]["score"]) == ("LONG", 46)
    assert (by["ETH-USDT-SWAP"]["decision"], by["ETH-USDT-SWAP"]["score"]) == ("SHORT", -80)
    assert report["rules_version"] == "signal-rules-1" and report["dry_run"] is False
    row = client.repo.get(by[SYM]["id"], as_of=LATER)
    assert (row.as_of, row.decision, row.score, row.quality) == (AS_OF, "LONG", 46, 100)
    assert row.created_at > row.as_of and row.created_at == CREATED + timedelta(seconds=1)  # created after scoring
    assert set(row.inputs) == {"instrument", "technical", "derivatives", "news", "macro", "ai"}
    assert row.inputs["technical"]["primary"]["last_close_time"] < iso(AS_OF)  # only candles closed by as_of
    assert row.params["min_abs_score"] == 40 and row.result["decision"] == "LONG"
    assert verify(row)["verified"] is True


def test_dry_run_stores_nothing_and_is_deterministic(client):
    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    a = run(client, dry_run=True)["signals"][0]
    b = run(client, dry_run=True)["signals"][0]
    assert client.repo.count() == 0 and a["id"] is None
    assert a["result"] == b["result"] and a["inputs"] == b["inputs"] and a["input_hash"] == b["input_hash"]


def test_no_look_ahead(client):
    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    before = run(client, dry_run=True)["signals"][0]
    # later data: a crash after as_of, OI collapsing, candles and news seen later
    from app.market_data.repository import CandleRepository
    from app.market_data.timeframes import Timeframe
    from tests.signals_helpers import seed_news
    from tests.ta_helpers import candles_from_closes

    CandleRepository(client.engine).save_candles(candles_from_closes([50000.0 - 500 * i for i in range(10)], Timeframe.H1,
                                                                     start=AS_OF, symbol=SYM, spread=5.0))
    seed_open_interest(client.engine, [500.0, 400.0, 300.0], last_end=AS_OF + timedelta(hours=3))
    seed_news(client.engine, client.settings, at=AS_OF + timedelta(minutes=30))
    after = run(client, dry_run=True)["signals"][0]
    assert after["inputs"] == before["inputs"] and after["result"] == before["result"]
    later = run(client, as_of=AS_OF + timedelta(hours=3), clock=Clock(AS_OF + timedelta(hours=4)), dry_run=True)
    assert later["signals"][0]["inputs"] != before["inputs"]  # the later data exists and is used for a later as_of


def test_stale_and_missing_data_give_no_trade(client):
    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    late = run(client, as_of=AS_OF + timedelta(days=1), clock=Clock(AS_OF + timedelta(days=1, minutes=5)),
               dry_run=True)["signals"][0]  # nothing collected since
    assert late["decision"] == "NO_TRADE" and late["coverage"] == 0.2  # only news (36 h after its collection) is left
    assert late["score"] == 0 and set(late["no_trade_reasons"]) == {"required_component_stale", "coverage_below_minimum",
                                                                     "no_direction"}
    tech = late["result"]["components"]["technical"]
    assert tech["status"] == "stale" and "stale" in tech["reason"]
    from tests.news_helpers import T0 as NEWS_SEEN

    quiet = run(client, as_of=NEWS_SEEN + timedelta(hours=49), clock=Clock(NEWS_SEEN + timedelta(hours=50)),
                dry_run=True)["signals"][0]  # no new news item for 49 h: collection is not evidently running
    assert quiet["inputs"]["news"]["coverage_ok"] is False and quiet["result"]["components"]["news"]["status"] == "missing"
    recent = run(client, as_of=NEWS_SEEN + timedelta(hours=47), clock=Clock(NEWS_SEEN + timedelta(hours=48)),
                 dry_run=True)["signals"][0]
    assert recent["inputs"]["news"]["coverage_ok"] is True
    empty = run(client, symbols=("SOL-USDT-SWAP",), dry_run=True)["signals"][0]
    assert empty["decision"] == "NO_TRADE" and "required_component_missing" in empty["no_trade_reasons"]
    assert empty["result"]["components"]["technical"]["reason"] == "primary timeframe: NO_DATA"


def test_event_risk_blocks_a_long(client):
    from app.macro.analysis import classify
    from app.macro.normalize import normalize_calendar
    from app.macro.parse import parse_calendar
    from app.macro.repository import MacroRepository
    from app.macro.sources import FED_TIMEZONE, SOURCES
    from tests.macro_helpers import calendar_body, row

    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    events, _ = normalize_calendar(parse_calendar(calendar_body([row("FOMC Meeting", "2026-11", "28", "8:00 a.m.",
                                                                     kind="FOMC")])).entries, FED_TIMEZONE)
    repo = MacroRepository(client.engine)  # 08:00 EST = 13:00 UTC: one hour after as_of, in the pre-event window
    res = repo.ingest_calendar(SOURCES["fed_calendar"], events, seen_at=AS_OF - timedelta(hours=3),
                               unlist_min_fraction=1.0)  # a one-event response must not unlist the calendar
    repo.save_analyses([(i, classify(e.name, e.meta)) for i, e in res.new_events], AS_OF - timedelta(hours=3))
    s = run(client, dry_run=True)["signals"][0]
    assert s["decision"] == "NO_TRADE" and s["no_trade_reasons"] == ["event_risk"]
    assert s["result"]["explanation"]["risks"][0].startswith("crypto-volatility event risk 60 (high)")


def test_ai_caution_is_point_in_time(client):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from app.ai_analyst.repository import AiRepository
    from app.database.models import NewsItem, NewsItemRevision

    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    with Session(client.engine) as session:
        item = session.scalars(select(NewsItem).order_by(NewsItem.id)).first()
        revision_id = session.scalar(select(NewsItemRevision.id).where(NewsItemRevision.item_id == item.id))

    def classify_at(created, model, market_wide=True, assets=()):
        AiRepository(client.engine).save(
            {"kind": "news_classification", "subject": f"news_revision:{revision_id}", "provider": "anthropic",
             "model_requested": model, "model_served": model, "prompt_version": "news-classify-1",
             "input_hash": "x" * 64, "input_chars": 100, "started_at": created, "finished_at": created, "status": "ok",
             "error_category": None, "error_message": None, "request_id": None, "stop_reason": "end_turn",
             "refusal_category": None, "fallback_used": False, "input_tokens": 1, "output_tokens": 1,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "estimated_cost_micro_usd": 1,
             "cost_basis": "test"},
            classification={"item_id": item.id, "revision_id": revision_id, "prompt_version": "news-classify-1",
                            "model": model, "created_at": created, "status": "valid",
                            "category": "regulation_policy", "importance": "high", "market_wide": market_wide,
                            "confidence": "medium", "summary": "A policy decision.",
                            "assets": [{"symbol": a, "evidence": a} for a in assets], "violations": []})

    classify_at(AS_OF + timedelta(minutes=1), "claude-opus-5-5")  # created after as_of: invisible
    assert run(client, dry_run=True)["signals"][0]["result"]["cautions"] == []
    classify_at(AS_OF - timedelta(hours=2), "claude-haiku-5-5", market_wide=False, assets=["ETH"])  # another coin
    assert run(client, dry_run=True)["signals"][0]["result"]["cautions"] == []
    classify_at(AS_OF - timedelta(hours=1), "claude-sonnet-5-5")
    s = run(client, dry_run=True)["signals"][0]
    assert [c["rule"] for c in s["result"]["cautions"]] == ["ai_high_importance_news"]
    raw = s["result"]["raw_score"]
    assert s["score"] == round(raw * 0.9 * 100) == 42 and s["decision"] == "LONG"  # caution only: same direction


def test_a_failing_component_is_isolated(client, monkeypatch):
    import app.derivatives.horizon_views as hv

    seed_market(client.engine, client.settings, 3.0, RISING_OI)

    def boom(*a, **kw):
        raise RuntimeError("derivatives exploded")

    monkeypatch.setattr(hv, "overview_view", boom)
    s = run(client, dry_run=True)["signals"][0]
    assert s["inputs"]["derivatives"] == {"status": "error",
                                          "error": "internal_error: RuntimeError: derivatives exploded"}
    assert s["inputs"]["technical"]["primary"]["status"] == "OK" and s["decision"] == "NO_TRADE"
    assert "required_component_error" in s["no_trade_reasons"]


def test_verification_detects_tampering_and_unknown_rules(client):
    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    signal_id = run(client)["signals"][0]["id"]
    with client.engine.begin() as conn:
        stored = conn.execute(Signal.__table__.select().where(Signal.id == signal_id)).one()
        changed = {**stored.result, "decision": "SHORT"}
        conn.execute(update(Signal).where(Signal.id == signal_id).values(result=changed))
    v = verify(client.repo.get(signal_id, as_of=LATER))
    assert (v["verified"], v["result_matches"], v["input_hash_matches"], v["differences"]) == (
        False, False, True, ["decision"])
    with client.engine.begin() as conn:  # an input edit the scorer does not read: the result still matches
        conn.execute(update(Signal).where(Signal.id == signal_id).values(
            result=stored.result, inputs={**stored.inputs, "instrument": {**stored.inputs["instrument"], "note": "x"}}))
    edited = verify(client.repo.get(signal_id, as_of=LATER))
    assert (edited["input_hash_matches"], edited["result_matches"], edited["verified"]) == (False, True, False)
    with client.engine.begin() as conn:
        conn.execute(update(Signal).where(Signal.id == signal_id).values(inputs=stored.inputs, rules_version="old-1"))
    old = verify(client.repo.get(signal_id, as_of=LATER))
    assert old["verified"] is None and "not available in this build" in old["reason"]


def test_a_stored_signal_survives_a_rule_change(client, monkeypatch):
    from app.signals import scoring

    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    signal_id = run(client)["signals"][0]["id"]
    monkeypatch.setitem(scoring.WEIGHTS, "technical", 0.0)  # a later (unversioned) edit of the weights
    row = client.repo.get(signal_id, as_of=LATER)
    assert row.result["score"] == 46 and row.decision == "LONG"  # stored: unchanged
    assert verify(row)["verified"] is False  # and the edit is detected: rules must be versioned


def test_invalid_generation_requests(client):
    from app.signals.service import InvalidRequest, parse_symbols

    for symbols, category in (("BTC-USD", "invalid_symbol"), ("", "invalid_symbol")):
        with pytest.raises(InvalidRequest) as exc:
            parse_symbols(symbols, client.settings)
        assert exc.value.category == category
    with pytest.raises(InvalidRequest, match="at most"):
        parse_symbols(",".join(f"A{i}-USDT-SWAP" for i in range(3)), settings(signal_max_symbols_per_run=2))
    for bad in ("30m", "1M", "1d", "15M"):  # 15m / 5m are valid since Stage 12; OKX "1M" is a month
        with pytest.raises(InvalidRequest, match="timeframe"):
            run(client, timeframe=bad)
    with pytest.raises(InvalidRequest, match="future"):
        run(client, as_of=CREATED + timedelta(hours=1))
    assert parse_symbols("btc-usdt-swap, BTC-USDT-SWAP", client.settings) == [SYM]


# ------------------------------------------------------------------ API


def produce(c):
    seed_market(c.engine, c.settings, 3.0, RISING_OI)
    first = run(c, clock=Clock(CREATED))["signals"][0]["id"]
    second = run(c, as_of=AS_OF + timedelta(minutes=30), clock=Clock(CREATED + timedelta(minutes=30)))["signals"][0]["id"]
    four = run(c, timeframe="4H", clock=Clock(CREATED + timedelta(minutes=40)))["signals"][0]["id"]
    return first, second, four


def test_latest_history_and_point_in_time(client):
    first, second, four = produce(client)
    latest = get(client, "/signals/latest", as_of=iso(LATER))
    assert [(s["id"], s["timeframe"]) for s in latest["signals"]] == [(second, "1H"), (four, "4H")]
    assert set(latest["signals"][0]) == {"id", "exchange", "symbol", "timeframe", "as_of", "created_at",
                                         "rules_version", "decision", "score", "quality", "coverage", "agreement",
                                         "summary", "no_trade_reasons"}
    assert [s["id"] for s in get(client, "/signals/latest", as_of=iso(CREATED + timedelta(minutes=1)))["signals"]] == [first]
    assert get(client, "/signals/latest", as_of=iso(CREATED - timedelta(seconds=1)))["count"] == 0
    assert [s["id"] for s in get(client, "/signals/latest", as_of=iso(LATER), timeframe="4H")["signals"]] == [four]
    hist = get(client, "/signals/history", symbol=SYM, as_of=iso(LATER), timeframe="1H")
    assert [s["id"] for s in hist["signals"]] == [second, first] and hist["total_matching"] == 2
    page = get(client, "/signals/history", symbol=SYM, as_of=iso(LATER), limit=1)
    assert page["next_offset"] == 1 and page["total_matching"] == 3
    assert get(client, "/signals/history", symbol=SYM, as_of=iso(LATER), decision="short")["total_matching"] == 0
    window = get(client, "/signals/history", symbol=SYM, as_of=iso(LATER), start=iso(AS_OF + timedelta(minutes=10)))
    assert [s["id"] for s in window["signals"]] == [second]


def test_detail_explanation_verify_and_rules(client):
    first, _, _ = produce(client)
    detail = get(client, f"/signals/{first}", as_of=iso(LATER))["signal"]
    assert detail["verifiable"] is True and set(detail["inputs"]) == {"instrument", "technical", "derivatives", "news",
                                                                       "macro", "ai"}
    assert detail["result"]["decision"] == detail["decision"] == "LONG" and len(detail["input_hash"]) == 64
    exp = get(client, f"/signals/{first}/explanation", as_of=iso(LATER))
    assert set(exp["components"]) == {"technical", "derivatives", "news", "macro", "ai"}
    assert exp["explanation"]["positive"] and "not a probability" in exp["explanation"]["not_a_probability"]
    assert get(client, f"/signals/{first}/verify", as_of=iso(LATER))["verified"] is True
    for path in (f"/signals/{first}", f"/signals/{first}/explanation", f"/signals/{first}/verify", "/signals/999999"):
        r = client.get(path, params={"as_of": iso(CREATED - timedelta(seconds=1))})
        assert r.status_code == 404 and r.json()["error"]["category"] == "not_found"
    rules = get(client, "/signals/rules")
    assert rules["rules_version"] == "signal-rules-1" and rules["weights"]["technical"] == 0.45


@pytest.mark.parametrize("path,params,category", [
    ("/signals/latest", {"symbols": "BTCUSDT"}, "invalid_symbol"), ("/signals/latest", {"timeframe": "7m"}, "invalid_timeframe"),
    ("/signals/history", {"symbol": "BTC-USDT-SWAP", "decision": "BUY"}, "invalid_parameter"),
    ("/signals/history", {"symbol": "BTC-USDT-SWAP", "start": "2026-01-01T00:00:00Z", "end": "2027-06-01T00:00:00Z"},
     "invalid_parameter"),
    ("/signals/history", {"symbol": "BTC-USDT-SWAP,ETH-USDT-SWAP"}, "invalid_symbol"),
    ("/signals/latest", {"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"),
])
def test_invalid_parameters_use_the_error_envelope(client, path, params, category):
    r = client.get(path, params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


def test_infrastructure_and_untouched_contracts(client):
    app.dependency_overrides[get_engine] = lambda: None
    for path in ("/signals/latest", "/signals/1", "/signals/1/verify"):
        assert client.get(path).status_code == 503
    assert client.get("/signals/history", params={"symbol": SYM}).json()["error"]["category"] == "database_not_configured"
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    app.dependency_overrides[get_engine] = lambda: bare
    assert client.get("/signals/latest").json()["error"]["category"] == "database_error"
    bare.dispose()
    app.dependency_overrides[get_engine] = lambda: client.engine
    assert client.post("/signals/latest").status_code == 405 and client.post("/signals/1").status_code == 405
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items()}
    assert {p for p in paths if p.startswith("/signals")} == SIGNAL_ROUTES
    assert all(paths[p] == ["get"] for p in SIGNAL_ROUTES)
    produce(client)
    overview = get(client, "/derivatives/overview/okx/BTC-USDT-SWAP", as_of=iso(LATER))
    assert list(overview) == list(OVERVIEW_KEYS) and "NO_TRADE" not in json.dumps(overview)
    assert "contract_version" in get(client, "/macro/risk", as_of=iso(LATER))


# ------------------------------------------------------------------ CLI


def run_cli(c, capsys, *args, **kw):
    code = cli.main(list(args), engine=c.engine, **kw)
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_equals_the_api(client, capsys):
    first, _, _ = produce(client)
    a = iso(LATER)
    cases = [(["latest", "--as-of", a, "--symbols", SYM], ("/signals/latest", {"as_of": a, "symbols": SYM})),
             (["history", "--symbol", SYM, "--as-of", a, "--timeframe", "1H", "--rows", "1"],
              ("/signals/history", {"symbol": SYM, "as_of": a, "timeframe": "1H", "limit": 1})),
             (["show", str(first), "--as-of", a], (f"/signals/{first}", {"as_of": a})),
             (["explain", str(first), "--as-of", a], (f"/signals/{first}/explanation", {"as_of": a})),
             (["verify", str(first), "--as-of", a], (f"/signals/{first}/verify", {"as_of": a})),
             (["rules"], ("/signals/rules", {}))]
    for argv, (path, params) in cases:
        code, out, _ = run_cli(client, capsys, *argv)
        assert code == 0 and json.loads(out) == get(client, path, **params), argv


def test_cli_generate_and_exit_codes(client, capsys, monkeypatch):
    seed_market(client.engine, client.settings, 3.0, RISING_OI)
    code, out, _ = run_cli(client, capsys, "generate", "--symbols", f"{SYM},SOL-USDT-SWAP", "--as-of", iso(AS_OF),
                           clock=Clock())
    report = json.loads(out)
    assert code == 0 and [s["decision"] for s in report["signals"]] == ["LONG", "NO_TRADE"]  # NO TRADE is a result
    assert client.repo.count() == 2
    code, out, _ = run_cli(client, capsys, "generate", "--symbols", SYM, "--as-of", iso(AS_OF), "--dry-run",
                           clock=Clock())
    assert code == 0 and json.loads(out)["signals"][0]["id"] is None and client.repo.count() == 2
    assert run_cli(client, capsys, "generate", "--symbols", "BTC-USD", clock=Clock())[0] == 2
    assert run_cli(client, capsys, "generate", "--symbols", SYM, "--as-of", "2999-01-01T00:00:00Z", clock=Clock())[0] == 2
    assert run_cli(client, capsys, "show", "999999")[0] == 2
    assert run_cli(client, capsys, "history", "--symbol", SYM, "--decision", "BUY")[0] == 2
    signal_id = report["signals"][0]["id"]
    with client.engine.begin() as conn:
        conn.execute(update(Signal).where(Signal.id == signal_id).values(score=-1, decision="SHORT",
                                                                         result={"decision": "SHORT"}))
    assert run_cli(client, capsys, "verify", str(signal_id))[0] == 1
    with pytest.raises(SystemExit) as exc:
        cli.main(["latest", "--as-of", "2026-11-29T00:00:00"], engine=client.engine)  # naive timestamp
    assert exc.value.code == 2
    monkeypatch.setattr("app.database.get_engine", lambda: None)
    assert cli.main(["latest"]) == 2 and "AFA_DATABASE_URL is not set" in capsys.readouterr().err
    assert cli.main(["rules"]) == 0  # needs no database
