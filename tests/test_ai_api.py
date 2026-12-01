"""Stage 10: the read-only /ai API and the AI analyst CLI - envelopes, point-in-time visibility (an output exists only
from its creation), the side-by-side rule comparison, filters, paging, validation, errors, secrets, CLI parity and
exit codes, the single-instance lock, and the untouched Stage 7.5 / 8 / 9 contracts. Fake model only; no network."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import app.ai_analyst.__main__ as cli
import app.ai_analyst.api as ai_api
from app.ai_analyst.repository import AiRepository
from app.ai_analyst.service import classify_news, generate_commentary
from app.database import get_engine
from app.derivatives.alignment import OVERVIEW_KEYS
from app.main import app
from tests.ai_helpers import (
    T_AI,
    Clock,
    FakeLLM,
    failed,
    news_output,
    ok,
    seed_macro,
    seed_news,
    settings,
)

AI_ROUTES = {"/ai/status", "/ai/news/classifications", "/ai/news/items/{item_id}", "/ai/commentary/{exchange}/{symbol}",
             "/ai/runs"}
AFTER = T_AI + timedelta(hours=1)


@pytest.fixture
def client(engine, monkeypatch):
    s = settings(ai_api_key="sk-ant-must-not-leak")
    monkeypatch.setattr(ai_api, "get_settings", lambda: s)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    app.dependency_overrides[get_engine] = lambda: engine
    c = TestClient(app)
    c.engine, c.repo, c.settings = engine, AiRepository(engine), s
    seed_news(engine, s)
    seed_macro(engine, s)
    yield c
    app.dependency_overrides.clear()


def get(c, path, **params):
    r = c.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def iso(t):
    return t.isoformat()


def produce(c, n=4, llm=None, at=T_AI):
    report = classify_news(c.settings, c.repo, llm or FakeLLM(), clock=Clock(at), limit=n)
    return report


# ------------------------------------------------------------------ classifications


def test_classifications_envelope_comparison_and_point_in_time(client):
    report = produce(client, 4)
    created = [client.repo.classifications(as_of=AFTER)[i].created_at for i in range(4)]
    body = get(client, "/ai/news/classifications", as_of=iso(AFTER))
    assert set(body) == {"as_of", "window", "filters", "offset", "limit", "count", "total_matching", "next_offset",
                         "classifications", "meaning", "limitations"}
    assert body["total_matching"] == 4 and body["window"]["hours"] == 72
    row = body["classifications"][0]
    assert set(row) == {"id", "item_id", "revision_id", "run_id", "created_at", "model", "prompt_version", "status",
                        "news", "classification", "violations", "rules", "agreement"}
    assert row["classification"]["confidence_meaning"].endswith("not a probability")
    assert row["news"]["is_current_revision"] is True and row["news"]["title"]
    assert row["rules"]["rules_version"] == "news-rules-1"  # the Stage 8 analysis of the same revision
    assert row["agreement"]["category"] in ("agree", "disagree")
    assert {r["revision_id"] for r in body["classifications"]} == {i["revision_id"] for i in report["items"]}
    # visible only from creation: before the first one nothing, in between only the earlier ones
    assert get(client, "/ai/news/classifications", as_of=iso(T_AI - timedelta(seconds=1)))["total_matching"] == 0
    middle = sorted(created)[1]
    assert get(client, "/ai/news/classifications", as_of=iso(middle))["total_matching"] == 2


def test_classification_filters_paging_and_item_detail(client):
    script = [lambda r: ok(news_output(r, category="macro_policy", importance="high")),
              lambda r: ok(news_output(r, category="regulation_enforcement"))]
    produce(client, 3, FakeLLM(script=script))
    a = iso(AFTER)
    assert get(client, "/ai/news/classifications", as_of=a, category="macro_policy")["total_matching"] == 1
    assert get(client, "/ai/news/classifications", as_of=a, importance="HIGH")["total_matching"] == 1
    agree = get(client, "/ai/news/classifications", as_of=a, agreement="agree")["total_matching"]
    disagree = get(client, "/ai/news/classifications", as_of=a, agreement="disagree")["total_matching"]
    assert agree + disagree == 3
    page = get(client, "/ai/news/classifications", as_of=a, limit=2)
    assert page["next_offset"] == 2 and page["count"] == 2
    rest = get(client, "/ai/news/classifications", as_of=a, limit=2, offset=2)
    assert rest["next_offset"] is None and rest["count"] == 1
    item_id = page["classifications"][0]["item_id"]
    detail = get(client, f"/ai/news/items/{item_id}", as_of=a)
    assert detail["item_id"] == item_id and len(detail["classifications"]) == 1
    assert get(client, f"/ai/news/items/{item_id}", as_of=iso(T_AI - timedelta(seconds=1)))["classifications"] == []
    r = client.get("/ai/news/items/999999", params={"as_of": a})
    assert r.status_code == 404 and r.json()["error"]["category"] == "not_found"


@pytest.mark.parametrize("path,params,category", [
    ("/ai/news/classifications", {"category": "moon"}, "invalid_parameter"),
    ("/ai/news/classifications", {"agreement": "maybe"}, "invalid_parameter"),
    ("/ai/runs", {"kind": "trade"}, "invalid_parameter"), ("/ai/runs", {"status": "great"}, "invalid_parameter"),
    ("/ai/news/classifications", {"as_of": "2999-01-01T00:00:00Z"}, "invalid_as_of"),
    ("/ai/runs", {"as_of": "2026-11-29T00:00:00"}, "invalid_as_of"),
])
def test_invalid_parameters_use_the_error_envelope(client, path, params, category):
    r = client.get(path, params=params)
    assert r.status_code == 422 and r.json()["error"]["category"] == category


@pytest.mark.parametrize("path,params", [("/ai/news/classifications", {"hours": 721}), ("/ai/runs", {"limit": 501}),
                                         ("/ai/news/classifications", {"limit": 201}), ("/ai/runs", {"offset": 10001}),
                                         ("/ai/commentary/okx/BTC-USDT-SWAP", {"history": 51}),
                                         ("/ai/commentary/okx/BTCUSDT", {}), ("/ai/commentary/binance/BTC-USDT-SWAP", {}),
                                         ("/ai/news/items/0", {})])
def test_bounds_are_enforced(client, path, params):
    assert client.get(path, params=params).status_code == 422


# ------------------------------------------------------------------ commentary and runs


def test_commentary_point_in_time(client):
    empty = get(client, "/ai/commentary/okx/BTC-USDT-SWAP", as_of=iso(AFTER))
    assert empty["latest"] is None and empty["history"] == []
    generate_commentary(client.settings, client.engine, client.repo, FakeLLM(), symbol="BTC-USDT-SWAP", clock=Clock())
    generate_commentary(client.settings, client.engine, client.repo, FakeLLM(), symbol="BTC-USDT-SWAP",
                        clock=Clock(T_AI + timedelta(minutes=10)))
    body = get(client, "/ai/commentary/okx/btc-usdt-swap", as_of=iso(AFTER))
    assert body["symbol"] == "BTC-USDT-SWAP" and len(body["history"]) == 2
    latest = body["latest"]
    assert latest["input_as_of"] == iso(T_AI + timedelta(minutes=10)) and latest["status"] == "valid"
    assert set(latest["input_snapshot"]["components"]) == {"funding", "open_interest", "long_short", "liquidations",
                                                           "price", "news", "macro"}
    assert latest["output"]["observations"][0]["evidence"] == ["components.macro.data.next_high_impact_event.name"]
    earlier = get(client, "/ai/commentary/okx/BTC-USDT-SWAP", as_of=iso(T_AI + timedelta(minutes=5)))
    assert len(earlier["history"]) == 1 and earlier["latest"]["input_as_of"] == iso(T_AI)
    assert get(client, "/ai/commentary/okx/BTC-USDT-SWAP", as_of=iso(T_AI))["latest"] is None  # created after T_AI


def test_runs_and_status(client):
    produce(client, 2, FakeLLM(script=[failed("refused", "refusal")]))
    runs = get(client, "/ai/runs", as_of=iso(AFTER))
    assert runs["total_matching"] == 2 and {r["status"] for r in runs["runs"]} == {"ok", "refused"}
    refused = next(r for r in runs["runs"] if r["status"] == "refused")
    assert refused["error"] == {"category": "refusal", "message": "failed"} and refused["refusal_category"] == "cyber"
    assert refused["estimated_cost_usd"] == "0.004200"  # 800 x $4 + 50 x $20 per million and refused["usage"]["input_tokens"] == 800
    assert get(client, "/ai/runs", as_of=iso(AFTER), status="ok", kind="news_classification")["total_matching"] == 1
    assert get(client, "/ai/runs", as_of=iso(T_AI - timedelta(seconds=1)))["total_matching"] == 0
    status = get(client, "/ai/status")
    assert (status["enabled"], status["scheduled"], status["trading_authority"]) == (True, False, False)
    assert status["credentials"]["AFA_AI_API_KEY"] is True and status["model"] == "claude-opus-5-5"
    assert status["stored"]["ai_runs"] == 2 and status["refusal_fallback"]["fallbacks"] == "default"
    assert status["price_usd_per_mtok"] == {"input": "4", "output": "20", "basis": "list price for claude-opus-5-5"}
    for body in (status, runs, get(client, "/ai/news/classifications", as_of=iso(AFTER))):
        assert "sk-ant-must-not-leak" not in json.dumps(body)


# ------------------------------------------------------------------ infrastructure


def test_no_database_missing_tables_and_read_only(client):
    app.dependency_overrides[get_engine] = lambda: None
    for path in AI_ROUTES:
        r = client.get(path.replace("{item_id}", "1").replace("{exchange}", "okx").replace("{symbol}", "BTC-USDT-SWAP"))
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_not_configured"
    bare = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    app.dependency_overrides[get_engine] = lambda: bare
    for path in ("/ai/runs", "/ai/status", "/ai/news/classifications"):
        r = client.get(path)
        assert r.status_code == 503 and r.json()["error"]["category"] == "database_error"
    bare.dispose()
    app.dependency_overrides[get_engine] = lambda: client.engine
    assert client.post("/ai/runs").status_code == 405 and client.post("/ai/status").status_code == 405


def test_routes_are_additive_read_only_and_earlier_contracts_are_unchanged(client):
    paths = {p: sorted(ops) for p, ops in app.openapi()["paths"].items()}
    ai = {p for p in paths if p.startswith("/ai")}
    assert ai == AI_ROUTES and all(paths[p] == ["get"] for p in ai)
    produce(client, 2)
    generate_commentary(client.settings, client.engine, client.repo, FakeLLM(), symbol="BTC-USDT-SWAP", clock=Clock())
    overview = get(client, "/derivatives/overview/okx/BTC-USDT-SWAP", as_of=iso(AFTER))
    assert list(overview) == list(OVERVIEW_KEYS)
    assert list(overview["components"]) == ["funding", "open_interest", "long_short", "liquidations", "price"]
    assert "ai_" not in json.dumps(overview) and "commentary" not in json.dumps(overview)
    news = get(client, "/news/items", as_of=iso(AFTER), hours=720, limit=5)
    assert all("ai" not in item for item in news["items"])
    assert set(get(client, "/macro/risk", as_of=iso(AFTER))) >= {"contract_version", "market_wide_risk"}


# ------------------------------------------------------------------ CLI


def run_cli(c, capsys, *args, llm=None, **kw):
    code = cli.main(list(args), engine=c.engine, llm_factory=lambda s: llm or FakeLLM(), **kw)
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_output_equals_the_api(client, capsys):
    produce(client, 3)
    generate_commentary(client.settings, client.engine, client.repo, FakeLLM(), symbol="ETH-USDT-SWAP", clock=Clock())
    a = iso(AFTER)
    cases = [(["classifications", "--as-of", a, "--hours", "48", "--rows", "2", "--offset", "1"],
              ("/ai/news/classifications", {"as_of": a, "hours": 48, "limit": 2, "offset": 1})),
             (["commentaries", "--symbol", "eth-usdt-swap", "--as-of", a, "--history", "3"],
              ("/ai/commentary/okx/ETH-USDT-SWAP", {"as_of": a, "history": 3})),
             (["runs", "--as-of", a, "--hours", "12", "--kind", "news_classification"],
              ("/ai/runs", {"as_of": a, "hours": 12, "kind": "news_classification"}))]
    for argv, (path, params) in cases:
        code, out, _ = run_cli(client, capsys, *argv)
        assert code == 0 and json.loads(out) == get(client, path, **params), argv
    item_id = get(client, "/ai/news/classifications", as_of=a)["classifications"][0]["item_id"]
    code, out, _ = run_cli(client, capsys, "item", str(item_id), "--as-of", a)
    assert code == 0 and json.loads(out) == get(client, f"/ai/news/items/{item_id}", as_of=a)
    code, out, _ = run_cli(client, capsys, "status", clock=Clock(AFTER))
    cli_status, api_status = json.loads(out), get(client, "/ai/status")
    for body in (cli_status, api_status):
        body.pop("now"), body.pop("budget")
    assert cli_status == api_status


def test_cli_generates_within_limits(client, capsys):
    code, out, _ = run_cli(client, capsys, "classify-news", "--limit", "2", clock=Clock())
    report = json.loads(out)
    assert code == 0 and [i["status"] for i in report["items"]] == ["ok", "ok"]
    code, out, _ = run_cli(client, capsys, "commentary", "--symbol", "BTC-USDT-SWAP", clock=Clock())
    assert code == 0 and json.loads(out)["item"]["status"] == "ok"
    code, out, _ = run_cli(client, capsys, "classify-news", "--limit", "1", "--dry-run", clock=Clock())
    dry = json.loads(out)
    assert code == 0 and dry["items"][0]["status"] == "dry_run" and client.repo.counts()["ai_runs"] == 3
    code, out, _ = run_cli(client, capsys, "classify-news", "--limit", "1",
                           llm=FakeLLM(script=[failed("refused", "refusal")]), clock=Clock())
    assert code == 1 and json.loads(out)["items"][0]["status"] == "refused"


def test_cli_exit_codes_and_lock(client, capsys, monkeypatch):
    disabled = settings(ai_enabled=False)
    monkeypatch.setattr(cli, "get_settings", lambda: disabled)
    assert run_cli(client, capsys, "classify-news")[0] == 3
    assert run_cli(client, capsys, "commentary", "--symbol", "BTC-USDT-SWAP")[0] == 3
    code, out, _ = run_cli(client, capsys, "commentary", "--symbol", "BTC-USDT-SWAP", "--dry-run", clock=Clock())
    assert code == 0 and json.loads(out)["status"] == "dry_run"  # no flag and no credentials needed
    monkeypatch.setattr(cli, "get_settings", lambda: client.settings)
    assert run_cli(client, capsys, "commentary", "--symbol", "BTC-USD", clock=Clock())[0] == 2
    assert run_cli(client, capsys, "commentary", "--symbol", "BTC-USDT-SWAP", "--as-of", "2026-11-01T00:00:00Z",
                   clock=Clock())[0] == 2  # too old: look-ahead protection
    assert run_cli(client, capsys, "classify-news", "--limit", "0")[0] == 2
    assert run_cli(client, capsys, "classifications", "--category", "moon")[0] == 2
    assert run_cli(client, capsys, "runs", "--as-of", "2999-01-01T00:00:00Z")[0] == 2
    assert run_cli(client, capsys, "item", "999999")[0] == 2
    assert run_cli(client, capsys, "commentaries", "--symbol", "BTC")[0] == 2
    tight = settings(ai_max_input_chars=1000)
    monkeypatch.setattr(cli, "get_settings", lambda: tight)
    code, out, _ = run_cli(client, capsys, "classify-news", "--limit", "1", clock=Clock())
    assert code == 1 and json.loads(out)["items"][0]["status"] == "not_sent_budget"
    monkeypatch.setattr(cli, "get_settings", lambda: client.settings)
    from app.market_data.stream.lock import SingleInstanceLock

    holder = SingleInstanceLock(client.engine, cli.LOCK_NAME)
    assert holder.try_acquire()
    try:
        assert run_cli(client, capsys, "classify-news", "--limit", "1", clock=Clock())[0] == 1
        assert run_cli(client, capsys, "classify-news", "--limit", "1", "--dry-run", clock=Clock())[0] == 0
    finally:
        holder.release()
    with pytest.raises(SystemExit) as exc:
        cli.main(["runs", "--as-of", "2026-11-29T00:00:00"], engine=client.engine)  # naive timestamp
    assert exc.value.code == 2
    monkeypatch.setattr("app.database.get_engine", lambda: None)
    assert cli.main(["status"]) == 2 and "AFA_DATABASE_URL is not set" in capsys.readouterr().err


# ------------------------------------------------------------------ comparison details (found by mutation testing)


def test_agreement_is_computed_against_the_rule_analysis():
    from app.ai_analyst.views import _agreement

    rule = {"category": "delisting", "currencies": ["BTC", "ETH"]}
    assert _agreement("delisting", ["BTC", "SOL"], rule) == {
        "category": "agree", "assets_both": ["BTC"], "assets_model_only": ["SOL"], "assets_rules_only": ["ETH"]}
    assert _agreement("listing", [], rule)["category"] == "disagree"
    assert _agreement("listing", ["BTC"], None) == {"category": "no_rule_analysis", "assets_both": [],
                                                    "assets_model_only": ["BTC"], "assets_rules_only": []}


def test_a_later_revision_marks_the_classified_one_as_not_current(client):
    from app.news.repository import NewsRepository
    from app.news.sources import SOURCES
    from tests.news_helpers import item

    news = NewsRepository(client.engine)
    link = "https://www.federalreserve.gov/newsevents/pressreleases/synthetic-2.htm"
    news.ingest(SOURCES["fed_press_all"], [item("fed_press_all", "Synthetic release about BTC", link=link)],
                seen_at=T_AI - timedelta(minutes=30), story_window=timedelta(hours=48))
    produce(client, 1)
    news.ingest(SOURCES["fed_press_all"], [item("fed_press_all", "Synthetic release about BTC, corrected", link=link)],
                seen_at=T_AI + timedelta(minutes=30), story_window=timedelta(hours=48))
    before = get(client, "/ai/news/classifications", as_of=iso(T_AI + timedelta(minutes=10)))["classifications"][0]
    after = get(client, "/ai/news/classifications", as_of=iso(AFTER))["classifications"][0]
    assert before["news"]["title"] == after["news"]["title"] == "Synthetic release about BTC"
    assert (before["news"]["is_current_revision"], after["news"]["is_current_revision"]) == (True, False)
