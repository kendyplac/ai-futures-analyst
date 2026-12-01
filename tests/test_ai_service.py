"""Stage 10: the two AI jobs with a scripted fake model - news selection, every outcome (valid, partial, rejected by
the guard, refused, truncated, invalid, API errors), the cost limits, fatal errors, dry runs, and commentary inputs
(isolated components, insufficient data, as_of rules, no look-ahead). SQLite always, PostgreSQL when configured."""

from datetime import timedelta

import pytest

from app.ai_analyst import service
from app.ai_analyst.budget import estimate_input_tokens
from app.ai_analyst.prompts import NEWS_PROMPT_VERSION
from app.ai_analyst.repository import AiRepository
from app.ai_analyst.service import (
    AiDisabled,
    InvalidRequest,
    build_inputs,
    classify_news,
    generate_commentary,
)
from app.derivatives import horizon_views
from app.news.repository import NewsRepository
from tests.ai_helpers import (
    MACRO_SEEN,
    T_AI,
    Clock,
    FakeLLM,
    commentary_output,
    failed,
    inputs_of,
    news_item_of,
    news_output,
    ok,
    seed_macro,
    seed_news,
    settings,
)


@pytest.fixture
def env(engine):
    s = settings()
    seed_news(engine, s)
    seed_macro(engine, s)
    return {"engine": engine, "settings": s, "repo": AiRepository(engine)}


def classify(env, llm, **kw):
    s = kw.pop("s", env["settings"])
    return classify_news(s, env["repo"], llm, clock=kw.pop("clock", Clock()), **kw)


# ------------------------------------------------------------------ news classification


def test_classifies_the_newest_current_revisions_and_stores_them(env):
    llm = FakeLLM()
    report = classify(env, llm, limit=5)
    assert report["candidates"] == 5 and [i["status"] for i in report["items"]] == ["ok"] * 5
    assert report["stopped"] is None and report["prompt_version"] == NEWS_PROMPT_VERSION
    first = report["items"][0]
    assert (first["estimated_cost_usd"], first["usage"]["input_tokens"]) == ("0.008000", 1000)  # 1000 x $4 + 200 x $20
    req = llm.requests[0]
    assert (req.kind, req.effort, req.max_tokens) == ("news_classification", "low", 4000)
    payload = news_item_of(req)
    assert set(payload) == {"source", "publisher", "title", "summary", "published_at", "first_seen_at"}
    rows = env["repo"].classifications(as_of=T_AI + timedelta(hours=1))
    assert len(rows) == 5 and {r.status for r in rows} == {"valid"} and {r.model for r in rows} == {"claude-opus-5-5"}
    assert env["repo"].counts() == {"ai_runs": 5, "ai_news_classifications": 5, "ai_commentaries": 0}
    # a second run continues with the next ones; nothing is classified twice
    again = classify(env, FakeLLM(), limit=5)
    assert not {i["revision_id"] for i in again["items"]} & {i["revision_id"] for i in report["items"]}


def test_selection_rules(env):
    news = NewsRepository(env["engine"])
    total = news.counts()["news_items"]
    s_old = settings(ai_news_max_age_hours=1)  # the fixtures were seen 37 h before T_AI
    assert classify(env, FakeLLM(), s=s_old)["candidates"] == 0
    capped = classify(env, FakeLLM(), s=settings(ai_news_max_items_per_run=3), limit=50)
    assert capped["candidates"] == 3
    llm = FakeLLM(script=[failed("refused", "refusal"), failed("api_error", "server_error", usage=None)])
    r = classify(env, llm, limit=2)
    refused_rev, errored_rev = (i["revision_id"] for i in r["items"])
    nxt = classify(env, FakeLLM(), s=settings(ai_news_max_items_per_run=200, ai_max_requests_per_run=200), limit=200)
    picked = {i["revision_id"] for i in nxt["items"]}
    assert errored_rev in picked and refused_rev not in picked  # api_error is retried, a billed failure is not
    assert nxt["candidates"] == total - 3 - 1  # 3 classified, 1 billed failure


@pytest.mark.parametrize("result,status,stored", [
    (lambda r: ok(news_output(r, summary="BTC will rise after this listing.")), "rejected", False),
    (lambda r: ok(news_output(r, summary="You should buy ETH.")), "rejected", False),
    (lambda r: ok(news_output(r, assets=[{"symbol": "BTC", "evidence": "invented words"}])), "partial", True),
    (lambda r: failed("refused", "refusal"), "refused", False),
    (lambda r: failed("truncated", "max_tokens"), "truncated", False),
    (lambda r: failed("invalid_output", "schema_validation"), "invalid_output", False),
    (lambda r: failed("api_error", "rate_limited", usage=None), "api_error", False),
])
def test_outcomes_are_recorded(env, result, status, stored):
    report = classify(env, FakeLLM(script=[result]), limit=1)
    item = report["items"][0]
    assert item["status"] == status
    run = env["repo"].run(item["run_id"])
    assert run.status == ("ok" if status == "partial" else status)
    assert (item["output_id"] is not None) is stored
    if status == "rejected":
        assert run.error_category == "content_guard" and item["violations"][0]["field"] == "summary"
    if status == "partial":
        row = env["repo"].classifications(as_of=T_AI + timedelta(hours=1))[0]
        assert row.status == "partial" and row.assets == [] and row.violations[0]["rule"] == "evidence_not_in_text"
    if status == "api_error":
        assert (run.input_tokens, run.estimated_cost_micro_usd) == (None, None)
    else:
        assert run.input_tokens == (1000 if status in ("partial", "rejected") else 800)
        assert run.estimated_cost_micro_usd > 0


def test_fatal_errors_stop_the_job_and_unsent_requests_are_not_recorded(env):
    r = classify(env, FakeLLM(script=[failed("api_error", "authentication_error", usage=None)]), limit=3)
    assert [i["status"] for i in r["items"]] == ["api_error", "not_attempted", "not_attempted"]
    assert r["stopped"].startswith("authentication_error")
    r = classify(env, FakeLLM(script=[failed("api_error", "credentials_missing", "no credentials", usage=None)]), limit=2)
    assert [i["status"] for i in r["items"]] == ["not_sent", "not_attempted"] and r["items"][0]["run_id"] is None
    assert env["repo"].counts()["ai_runs"] == 1  # only the authentication error reached the provider


def test_the_request_budget_per_run(env):
    r = classify(env, FakeLLM(), s=settings(ai_max_requests_per_run=2), limit=4)
    assert [i["status"] for i in r["items"]] == ["ok", "ok", "not_sent_budget", "not_attempted"]
    assert "request budget per run" in r["stopped"] and r["budget"]["requests_this_run"] == 2


def test_the_daily_token_and_cost_budgets_are_hard_limits(env):
    s = settings(ai_max_output_tokens_news=4000)
    classify(env, FakeLLM(), s=s, limit=1)  # 1200 tokens used
    upcoming = classify(env, FakeLLM(), s=settings(ai_enabled=False), limit=3, dry_run=True)["items"]
    worst = max(estimate_input_tokens(i["input_chars"]) for i in upcoming) + 4000  # worst case of one request
    tight = settings(ai_max_output_tokens_news=4000, ai_daily_token_budget=1200 + worst + 500)
    r = classify(env, FakeLLM(), s=tight, limit=3)  # one more fits; after it (2400 used) the next worst case does not
    assert [i["status"] for i in r["items"]][:2] == ["ok", "not_sent_budget"] and "daily token budget" in r["stopped"]
    used = env["repo"].usage_since(T_AI - timedelta(hours=1))
    assert used["tokens"] <= tight.ai_daily_token_budget
    cheap = settings(ai_daily_cost_budget_usd=0.05)  # worst case of one request is about 0.08 USD
    r = classify(env, FakeLLM(), s=cheap, limit=1)
    assert r["items"][0]["status"] == "not_sent_budget" and "daily cost budget" in r["stopped"]
    window = classify(env, FakeLLM(), s=tight, limit=1, clock=Clock(T_AI + timedelta(hours=25)))
    assert window["items"][0]["status"] == "ok"  # the 24-hour window rolled on


def test_oversized_input_is_refused_not_truncated(env):
    r = classify(env, FakeLLM(), s=settings(ai_max_input_chars=1000), limit=1)
    assert r["items"][0]["status"] == "not_sent_budget" and "exceeds ai_max_input_chars" in r["items"][0]["reason"]


def test_disabled_and_dry_run(env):
    with pytest.raises(AiDisabled):
        classify(env, FakeLLM(), s=settings(ai_enabled=False))
    llm = FakeLLM()
    r = classify(env, llm, s=settings(ai_enabled=False), limit=2, dry_run=True)
    assert llm.requests == [] and env["repo"].counts()["ai_runs"] == 0 and r["budget"] is None
    item = r["items"][0]
    assert item["status"] == "dry_run" and item["request"]["output_config"]["effort"] == "low"
    assert item["request"]["fallbacks"] == "default" and item["estimated_input_tokens_upper"] > 0
    with pytest.raises(InvalidRequest):
        classify(env, llm, limit=0)


# ------------------------------------------------------------------ commentary


def commentary(env, llm, **kw):
    s = kw.pop("s", env["settings"])
    return generate_commentary(s, env["engine"], env["repo"], llm, symbol=kw.pop("symbol", "BTC-USDT-SWAP"),
                               clock=kw.pop("clock", Clock()), **kw)


def test_commentary_from_isolated_point_in_time_inputs(env):
    llm = FakeLLM()
    r = commentary(env, llm)
    assert r["status"] == "ok" and r["item"]["output_id"] is not None and r["as_of"] == T_AI
    req = llm.requests[0]
    assert (req.kind, req.effort, req.max_tokens, req.subject) == ("commentary", "medium", 12000, "okx:BTC-USDT-SWAP")
    snap = inputs_of(req)
    assert set(snap["components"]) == {"funding", "open_interest", "long_short", "liquidations", "price", "news",
                                       "macro"}
    assert {c["status"] for c in snap["components"].values()} == {"available"}
    assert snap["components"]["macro"]["data"]["coverage"]["status"] == "OK"
    assert "funding 24h: NO_DATA" in snap["system_data_gaps"] and snap["instrument"]["as_of"] == T_AI.isoformat()
    results_24h = snap["components"]["funding"]["data"]["results"]["24h"]
    assert "meaning" not in results_24h and results_24h["latest"] is None  # long texts dropped; nulls stay null
    stored = env["repo"].commentaries(exchange="okx", symbol="BTC-USDT-SWAP", as_of=T_AI + timedelta(hours=1))[0]
    assert stored.input_snapshot == snap and stored.output["headline"] == "Inputs at as_of"
    assert stored.system_data_gaps == snap["system_data_gaps"] and stored.status == "valid"


def test_a_failing_component_is_isolated(env, monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("derivatives exploded")

    monkeypatch.setattr(horizon_views, "overview_view", broken)
    llm = FakeLLM()
    r = commentary(env, llm)
    snap = inputs_of(llm.requests[0])
    assert r["status"] == "ok"
    for name in ("funding", "open_interest", "long_short", "liquidations", "price"):
        assert snap["components"][name] == {"status": "error", "data": None, "error": {
            "category": "internal_error", "message": "RuntimeError: derivatives exploded"}}
    assert snap["components"]["macro"]["status"] == snap["components"]["news"]["status"] == "available"
    assert "funding: unavailable (internal_error)" in snap["system_data_gaps"]
    bad = FakeLLM(script=[ok(commentary_output(observations=[
        {"component": "funding", "statement": "Funding was flat.", "evidence": ["components.funding.error"]}]))])
    r = commentary(env, bad)
    assert r["status"] == "invalid_output" and r["item"]["error"]["category"] == "evidence_check"


def test_insufficient_data_sends_nothing(engine):
    llm = FakeLLM()
    r = generate_commentary(settings(), engine, AiRepository(engine), llm, symbol="BTC-USDT-SWAP", clock=Clock())
    assert r["status"] == "insufficient_data" and llm.requests == [] and r["item"] is None
    assert "macro: calendar coverage NO_DATA" in r["system_data_gaps"]


def test_commentary_as_of_rules_and_no_look_ahead(env):
    with pytest.raises(InvalidRequest, match="look-ahead"):
        commentary(env, FakeLLM(), as_of=T_AI - timedelta(hours=7))
    with pytest.raises(InvalidRequest, match="future"):
        commentary(env, FakeLLM(), as_of=T_AI + timedelta(minutes=5))
    for kw, category in (({"symbol": "BTC-USD"}, "invalid_symbol"), ({"timeframe": "7m"}, "invalid_timeframe"),
                         ({"exchange": "binance"}, "invalid_parameter")):
        with pytest.raises(InvalidRequest) as exc:
            commentary(env, FakeLLM(), **kw)
        assert exc.value.category == category
    # as_of before the macro calendar was collected: the inputs do not contain it
    early = MACRO_SEEN - timedelta(minutes=30)
    snap = build_inputs(env["engine"], env["settings"], exchange="okx", symbol="BTC-USDT-SWAP", as_of=early)
    assert snap["components"]["macro"]["data"]["coverage"]["status"] == "NO_DATA"
    late = build_inputs(env["engine"], env["settings"], exchange="okx", symbol="BTC-USDT-SWAP", as_of=MACRO_SEEN)
    assert late["components"]["macro"]["data"]["coverage"]["status"] == "OK"


def test_commentary_guard_partial_and_dry_run(env):
    r = commentary(env, FakeLLM(script=[ok(commentary_output(summary="BTC is likely to drop."))]))
    assert r["status"] == "rejected" and env["repo"].counts()["ai_commentaries"] == 0
    partial = commentary_output(observations=[
        commentary_output()["observations"][0],
        {"component": "news", "statement": "x", "evidence": ["components.news.data.nope"]}])
    r = commentary(env, FakeLLM(script=[ok(partial)]))
    assert r["status"] == "partial" and r["item"]["violations"][0]["rule"] == "evidence_unresolved"
    llm = FakeLLM()
    d = commentary(env, llm, s=settings(ai_enabled=False), dry_run=True)
    assert d["status"] == "dry_run" and llm.requests == [] and d["item"]["request"]["output_config"]["effort"] == "medium"
    assert d["input_snapshot"]["components"]["macro"]["status"] == "available"
    with pytest.raises(AiDisabled):
        commentary(env, llm, s=settings(ai_enabled=False))


def test_service_has_no_trading_dependencies():
    import ast
    import pathlib

    for path in pathlib.Path("app/ai_analyst").glob("*.py"):
        tree = ast.parse(path.read_text())
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any(m.startswith(("app.signals", "app.risk", "app.paper_trading", "app.telegram")) for m in names), path
    assert service.DERIVATIVE_COMPONENTS == ("funding", "open_interest", "long_short", "liquidations", "price")


# ------------------------------------------------------------------ boundaries (found by mutation testing)


def test_budget_boundaries_are_exact(env):
    from app.ai_analyst.budget import Budget

    assert estimate_input_tokens(1001) == 501 and estimate_input_tokens(1000) == 500
    s = settings(ai_max_input_chars=5000, ai_daily_token_budget=10_000, ai_daily_cost_budget_usd=10)
    budget = Budget(s, env["repo"], T_AI)
    assert budget.admit(input_chars=5000, max_tokens=4000) == (True, None)  # 2500 + 4000 <= 10000
    assert budget.admit(input_chars=5001, max_tokens=256)[0] is False  # over the size cap by one character
    exact = settings(ai_max_input_chars=20_000, ai_daily_token_budget=2500 + 4000)
    assert Budget(exact, env["repo"], T_AI).admit(input_chars=5000, max_tokens=4000) == (True, None)
    over = settings(ai_max_input_chars=20_000, ai_daily_token_budget=2500 + 4000 - 1)
    assert "daily token budget" in Budget(over, env["repo"], T_AI).admit(input_chars=5000, max_tokens=4000)[1]


def test_only_the_current_revision_of_an_item_is_classified(env):
    from app.news.sources import SOURCES
    from tests.news_helpers import item

    news, source, seen = NewsRepository(env["engine"]), SOURCES["fed_press_all"], T_AI - timedelta(hours=2)
    link = "https://www.federalreserve.gov/newsevents/pressreleases/synthetic-1.htm"
    for i, title in enumerate(("Federal Reserve announces a synthetic BTC custody statement",
                               "Federal Reserve announces a revised synthetic BTC custody statement")):
        news.ingest(source, [item("fed_press_all", title, link=link)], seen_at=seen + timedelta(minutes=5 * i),
                    story_window=timedelta(hours=48))
    first = classify(env, FakeLLM(), limit=1)["items"][0]
    picked = env["repo"].news_context([first["revision_id"]])[first["revision_id"]]
    assert picked["revision"] == 2 and picked["title"].startswith("Federal Reserve announces a revised")
    rest = classify(env, FakeLLM(), s=settings(ai_news_max_items_per_run=200, ai_max_requests_per_run=200), limit=200)
    assert picked["item_id"] not in {i["item_id"] for i in rest["items"]}  # revision 1 is never selected
