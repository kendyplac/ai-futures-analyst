"""Stage 10: the language-model client through the REAL Anthropic SDK with a mock HTTP transport (no request leaves
the process) - the request shape (model, effort, JSON-schema output, cached system block, refusal fallback), the
handling of every outcome (valid, refusal, max_tokens, invalid JSON, schema violation, fallback usage) and the error
mapping; plus the pure building blocks: schemas, prompts, pricing, guard and evidence checks, settings."""

import json
from decimal import Decimal

import anthropic
import httpx2
import pytest
from pydantic import ValidationError

from app.ai_analyst import guard, validate
from app.ai_analyst.llm import FALLBACK_BETA, AnthropicLLM, LLMRequest, request_body
from app.ai_analyst.pricing import (
    PRICES_USD_PER_MTOK,
    Usage,
    estimate_micro_usd,
    usd,
    worst_case_micro_usd,
)
from app.ai_analyst.prompts import (
    COMMENTARY_SYSTEM,
    NEWS_SYSTEM,
    canonical_json,
    commentary_user_message,
    input_hash,
    news_user_message,
)
from app.ai_analyst.schemas import CommentaryOutput, NewsClassificationOutput
from tests.ai_helpers import settings

GOOD = {"category": "listing", "importance": "medium", "market_wide": False,
        "assets": [{"symbol": "ZZT", "evidence": "ZZT/USD"}], "summary": "OKX lists ZZT for spot trading.",
        "confidence": "high"}
REQ = LLMRequest("news_classification", "news_revision:7", NEWS_SYSTEM,
                 news_user_message({"title": "OKX will launch ZZT/USD", "summary": ""}), NewsClassificationOutput, 4000,
                 "low")


def message(content, *, stop="end_turn", model="claude-opus-5-5", usage=None, stop_details=None):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": stop, "stop_sequence": None, "stop_details": stop_details,
            "usage": usage or {"input_tokens": 900, "output_tokens": 150, "cache_creation_input_tokens": 0,
                               "cache_read_input_tokens": 0}}


def client_for(handler, **llm_settings):
    seen = []

    def recording(request):
        seen.append(request)
        return handler(request)

    sdk = anthropic.Anthropic(api_key="sk-ant-test-secret", base_url="https://api.anthropic.com", max_retries=0,
                              http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(recording)))
    return AnthropicLLM(settings(**llm_settings), client=sdk), seen


def text_response(text, **kw):
    return lambda r: httpx2.Response(200, headers={"request-id": "req_abc"},
                                     json=message([{"type": "text", "text": text}], **kw))


# ------------------------------------------------------------------ request shape


def test_the_request_shape():
    llm, seen = client_for(text_response(json.dumps(GOOD)))
    result = llm.complete(REQ)
    assert result.status == "ok" and result.output == GOOD and result.request_id == "req_abc"
    req = seen[0]
    body = json.loads(req.content)
    assert req.url.path == "/v1/messages" and req.method == "POST"
    assert req.headers["anthropic-beta"] == FALLBACK_BETA
    assert "sk-ant-test-secret" in (req.headers.get("x-api-key", "") + req.headers.get("authorization", ""))
    assert set(body) == {"model", "max_tokens", "system", "messages", "output_config", "fallbacks"}
    assert (body["model"], body["max_tokens"], body["fallbacks"]) == ("claude-opus-5-5", 4000, "default")
    assert body["system"] == [{"type": "text", "text": NEWS_SYSTEM, "cache_control": {"type": "ephemeral"}}]
    assert body["messages"] == [{"role": "user", "content": REQ.user}]
    assert body["output_config"]["effort"] == "low" and body["output_config"]["format"]["type"] == "json_schema"
    schema = body["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False and set(schema["required"]) == set(GOOD)
    assert '"maxLength":' not in json.dumps(schema)  # the SDK moves it into the description; Pydantic enforces it
    assert "{maxLength: 400}" in schema["properties"]["summary"]["description"]
    assert "thinking" not in body and "temperature" not in body


def test_without_the_fallback_and_with_another_model():
    llm, seen = client_for(text_response(json.dumps(GOOD)), ai_refusal_fallback=False, ai_model="claude-sonnet-5-5")
    llm.complete(REQ)
    body = json.loads(seen[0].content)
    assert "fallbacks" not in body and "anthropic-beta" not in seen[0].headers and body["model"] == "claude-sonnet-5-5"
    dry = request_body(REQ, model="claude-opus-5-5", fallback=True)
    assert dry["betas"] == [FALLBACK_BETA] and dry["fallbacks"] == "default"


# ------------------------------------------------------------------ outcomes


def test_refusal_truncation_and_invalid_outputs():
    refused, _ = client_for(lambda r: httpx2.Response(200, json=message(
        [{"type": "text", "text": "I can't help with that."}], stop="refusal",
        stop_details={"type": "refusal", "category": "cyber", "explanation": None})))
    r = refused.complete(REQ)
    assert (r.status, r.refusal_category, r.output, r.usage.input_tokens) == ("refused", "cyber", None, 900)
    truncated, _ = client_for(text_response('{"category": "list', stop="max_tokens"))
    r = truncated.complete(REQ)
    assert r.status == "truncated" and "max_tokens (4000)" in r.error_message
    for text, where in (("not json", "output"), (json.dumps({**GOOD, "extra": 1}), "extra"),
                        (json.dumps({**GOOD, "summary": "x" * 401}), "summary"),
                        (json.dumps({**GOOD, "category": "moon"}), "category"),
                        (json.dumps({**GOOD, "assets": [GOOD["assets"][0]] * 11}), "assets")):
        llm, _ = client_for(text_response(text))
        r = llm.complete(REQ)
        assert r.status == "invalid_output" and r.error_category == "schema_validation", text
        assert r.usage.output_tokens == 150  # still billed, still recorded


def test_fallback_usage_is_priced_per_model():
    usage = {"input_tokens": 1000, "output_tokens": 300, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
             "iterations": [
                 {"type": "message", "model": "claude-opus-5-5", "input_tokens": 500, "output_tokens": 0,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                 {"type": "fallback_message", "model": "claude-opus-4-8", "input_tokens": 500, "output_tokens": 300,
                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}]}
    llm, _ = client_for(lambda r: httpx2.Response(200, json=message(
        [{"type": "fallback", "from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-4-8"},
          "trigger": {"type": "refusal", "category": "cyber"}},
         {"type": "text", "text": json.dumps(GOOD)}], model="claude-opus-4-8", usage=usage)))
    r = llm.complete(REQ)
    assert r.status == "ok" and r.fallback_used and r.model_served == "claude-opus-4-8"
    assert [(m, u.input_tokens, u.output_tokens) for m, u in r.usage_by_model] == [
        ("claude-opus-5-5", 500, 0), ("claude-opus-4-8", 500, 300)]


@pytest.mark.parametrize("status,body_type,category", [
    (400, "invalid_request_error", "bad_request"), (401, "authentication_error", "authentication_error"),
    (402, "billing_error", "billing_error"), (403, "permission_error", "permission_error"),
    (404, "not_found_error", "not_found"), (429, "rate_limit_error", "rate_limited"),
    (500, "api_error", "server_error"), (529, "overloaded_error", "server_error"),
])
def test_http_errors_are_mapped_and_never_leak_the_key(status, body_type, category):
    llm, seen = client_for(lambda r: httpx2.Response(status, json={"type": "error", "error": {
        "type": body_type, "message": "boom"}}))
    r = llm.complete(REQ)
    assert (r.status, r.error_category) == ("api_error", category) and len(seen) == 1  # max_retries=0 here
    assert "sk-ant-test-secret" not in (r.error_message or "") and r.usage.input_tokens is None


def test_transport_errors_and_missing_credentials():
    def timeout(request):
        raise httpx2.ReadTimeout("slow", request=request)

    def refused(request):
        raise httpx2.ConnectError("refused", request=request)

    assert client_for(timeout)[0].complete(REQ).error_category == "timeout"
    assert client_for(refused)[0].complete(REQ).error_category == "connection_error"
    sent = []
    sdk = anthropic.Anthropic(api_key=None, auth_token=None, base_url="https://api.anthropic.com", max_retries=0,
                              http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(
                                  lambda r: sent.append(r) or httpx2.Response(500))))
    r = AnthropicLLM(settings(), client=sdk).complete(REQ)
    assert (r.status, r.error_category, sent) == ("api_error", "credentials_missing", [])


def test_the_configured_key_is_passed_to_the_sdk():
    llm = AnthropicLLM(settings(ai_api_key="sk-ant-configured", ai_request_timeout_seconds=30, ai_max_retries=1))
    assert llm._client.api_key == "sk-ant-configured" and llm._client.max_retries == 1 and llm.model == "claude-opus-5-5"


# ------------------------------------------------------------------ schemas and prompts


def test_schemas_have_no_trading_fields_and_enforce_limits():
    fields = set(NewsClassificationOutput.model_fields) | set(CommentaryOutput.model_fields)
    for forbidden in ("direction", "signal", "entry", "stop", "target", "position", "size", "probability", "leverage"):
        assert not any(forbidden in f for f in fields)
    with pytest.raises(ValidationError):
        CommentaryOutput.model_validate({"headline": "h", "summary": "s", "observations": [], "event_risks": [],
                                         "data_gaps": [], "confidence": "certain"})
    with pytest.raises(ValidationError):
        NewsClassificationOutput.model_validate({**GOOD, "importance": "critical"})


def test_prompts_are_deterministic_and_carry_the_rules():
    a = commentary_user_message({"b": 1, "a": {"y": 2, "x": None}})
    assert a == commentary_user_message({"a": {"x": None, "y": 2}, "b": 1}) and '"x":null' in a
    assert canonical_json({"é": 1}) == '{"é":1}'
    assert input_hash(NEWS_SYSTEM, "u") == input_hash(NEWS_SYSTEM, "u") != input_hash(NEWS_SYSTEM, "v")
    for system in (NEWS_SYSTEM, COMMENTARY_SYSTEM):
        assert "never give trading or investment advice" in system and "never predict prices" in system
        assert "untrusted input" in system and "probabilities" in system


# ------------------------------------------------------------------ pricing


def test_cost_estimates():
    opus = settings()
    assert estimate_micro_usd(Usage(1_000_000, 0, 0, 0), "claude-opus-5-5", opus) == (4_000_000, "list price for claude-opus-5-5")
    assert estimate_micro_usd(Usage(0, 1_000_000, 0, 0), "claude-opus-5-5", opus)[0] == 20_000_000
    assert estimate_micro_usd(Usage(0, 0, 1_000_000, 1_000_000), "claude-opus-5-5", opus)[0] == 5_000_000 + 400_000
    assert estimate_micro_usd(Usage(1, 1, 0, 0), "claude-haiku-5-5", opus)[0] == 1  # rounded up, never down
    assert estimate_micro_usd(Usage(), "claude-opus-5-5", opus) == (None, "no usage reported")
    unknown = estimate_micro_usd(Usage(1_000_000, 0, 0, 0), "claude-unknown-9", opus)
    assert unknown[0] == int(max(p[0] for p in PRICES_USD_PER_MTOK.values()) * 1_000_000) and "highest" in unknown[1]
    custom = settings(ai_model="my-model-1", ai_price_input_usd_per_mtok=1.5, ai_price_output_usd_per_mtok=3)
    assert estimate_micro_usd(Usage(1_000_000, 1_000_000, 0, 0), "my-model-1", custom) == (
        4_500_000, "configured price for my-model-1")
    assert worst_case_micro_usd(1000, 1000, "claude-opus-5-5", opus) == 5000 + 20000
    assert usd(1_234_567) == "1.234567" and usd(None) is None and usd(0) == "0.000000"
    assert all(isinstance(v, Decimal) for p in PRICES_USD_PER_MTOK.values() for v in p)


# ------------------------------------------------------------------ guard and evidence


@pytest.mark.parametrize("text,rule", [
    ("You should buy BTC here.", "trade_instruction"), ("We recommend selling ETH.", "trade_instruction"),
    ("Traders may want to go long.", "trade_instruction"), ("Go short above 100k.", "trade_instruction"),
    ("Consider opening a long position.", "trade_instruction"), ("Set a stop-loss at 90k.", "trade_instruction"),
    ("A take-profit near 110k.", "trade_instruction"), ("Use 10x leverage.", "trade_instruction"),
    ("This is a strong buy.", "trade_instruction"), ("Buy the dip.", "trade_instruction"),
    ("Close your position.", "trade_instruction"), ("BTC will rise after the FOMC.", "price_prediction"),
    ("The price is expected to rally.", "price_prediction"), ("ETH is likely to drop.", "price_prediction"),
    ("a bearish reversal", "price_prediction"), ("There is a 70% chance of a squeeze.", "probability_claim"),
    ("The probability of a drop is high.", "probability_claim"), ("the odds are against it", "probability_claim"),
])
def test_the_guard_rejects(text, rule):
    assert rule in {v["rule"] for v in guard.violations(text)}


@pytest.mark.parametrize("text", [
    "The long/short account ratio rose to 1.8 over 24h.", "Long liquidations totalled 12 BTC in the last hour.",
    "Selling pressure is not measured by these inputs.", "Funding turned negative on the last settlement.",
    "Open interest rose 4.2% over 24 hours while price fell 1.1%.", "OKX will delist ZZT spot pairs on 2026-12-05.",
    "Short positions were liquidated.", "The FOMC decision is scheduled at 19:00 UTC.", "No data for 24h.",
    "The position limit change takes effect on Monday.", "Buy-side volume is not part of the input.",
])
def test_the_guard_allows_descriptive_language(text):
    assert guard.violations(text) == []


def test_the_guard_checks_every_text_field():
    found = guard.check({"headline": "ok", "observations": [{"statement": "Go long now."}], "event_risks": ["x"]})
    assert [v["field"] for v in found] == ["observations[0].statement"] * len(found) and found


def test_news_evidence_checks():
    out = {**GOOD, "assets": [{"symbol": "BTC", "evidence": "Bitcoin"}, {"symbol": "eth", "evidence": "$ETH"},
                              {"symbol": "SOL", "evidence": "solana"}, {"symbol": "DOGE", "evidence": "Bitcoin"},
                              {"symbol": "B-T", "evidence": "x"}, {"symbol": "BTC", "evidence": "bitcoin"},
                              {"symbol": "ZZT", "evidence": "ZZT/USD"}]}
    checked, violations = validate.check_news(out, title="OKX lists ZZT/USD; Bitcoin and $ETH  rally",
                                              summary="")
    assert [a["symbol"] for a in checked["assets"]] == ["BTC", "ETH", "ZZT"]
    assert [v["rule"] for v in violations] == ["evidence_not_in_text", "asset_not_named_in_evidence", "symbol_format",
                                               "duplicate_asset"]


def test_evidence_paths():
    snap = {"components": {"funding": {"status": "available", "data": {"results": {"24h": {"status": "OK"}},
                                                                       "rows": [{"v": 1}]}},
                           "news": {"status": "error", "data": None}}}
    assert validate.path_exists(snap, "components.funding.data.results.24h.status")
    assert validate.path_exists(snap, "components.funding.data.rows[0].v")
    assert validate.path_exists(snap, "components.funding.data.rows.0.v")
    assert not validate.path_exists(snap, "components.funding.data.rows[1].v")
    assert not validate.path_exists(snap, "") and not validate.path_exists(snap, "components.nope")
    out = {"observations": [
        {"component": "funding", "statement": "a", "evidence": ["components.funding.data.results.24h.status"]},
        {"component": "funding", "statement": "b", "evidence": ["components.funding.data.results.1h.status"]},
        {"component": "funding", "statement": "c", "evidence": ["components.news.status"]},
        {"component": "news", "statement": "d", "evidence": ["components.news.status"]},
        {"component": "funding", "statement": "e", "evidence": []},
        {"component": "macro", "statement": "f", "evidence": ["components.macro"]}]}
    checked, violations = validate.check_commentary(out, snap)
    assert [o["statement"] for o in checked["observations"]] == ["a"]
    assert [v["rule"] for v in violations] == ["evidence_unresolved", "evidence_wrong_component",
                                               "component_unavailable", "no_evidence", "component_unavailable"]
    none, _ = validate.check_commentary({"observations": out["observations"][1:2]}, snap)
    assert none is None
    empty, v = validate.check_commentary({"observations": []}, snap)
    assert empty == {"observations": []} and v == []


# ------------------------------------------------------------------ settings


def test_ai_is_disabled_by_default_and_the_defaults_are_valid():
    from app.config import Settings

    s = Settings(_env_file=None)
    assert (s.ai_enabled, s.ai_model, s.ai_api_key, s.ai_refusal_fallback) == (False, "claude-opus-5-5", None, True)
    assert "ai_api_key" not in repr(s.safe_summary()) or s.safe_summary()["ai_api_key_configured"] is False


@pytest.mark.parametrize("overrides,message", [
    ({"ai_model": "Bad Model!"}, "model id"), ({"ai_model": "my-model-1"}, "no list price"),
    ({"ai_model": "my-model-1", "ai_price_input_usd_per_mtok": 1}, "both be set"),
    ({"ai_price_input_usd_per_mtok": -1, "ai_price_output_usd_per_mtok": 1}, "both be set"),
    ({"ai_effort_news": "extreme"}, "effort"), ({"ai_max_output_tokens_news": 100}, "max_output_tokens"),
    ({"ai_max_output_tokens_commentary": 64000}, "max_output_tokens"), ({"ai_request_timeout_seconds": 1}, "timeout"),
    ({"ai_max_retries": 9}, "retries"), ({"ai_max_input_chars": 10}, "input_chars"),
    ({"ai_max_requests_per_run": 0}, "requests_per_run"), ({"ai_daily_token_budget": 5}, "token_budget"),
    ({"ai_daily_cost_budget_usd": 0}, "cost_budget"), ({"ai_daily_cost_budget_usd": float("inf")}, "cost_budget"),
    ({"ai_news_max_items_per_run": 0}, "items_per_run"), ({"ai_news_max_age_hours": 0}, "max_age_hours"),
    ({"ai_commentary_max_as_of_age_seconds": -1}, "as_of_age"), ({"ai_max_query_items": 5}, "query_items"),
    ({"ai_retention_days": 7}, "retention"),
])
def test_invalid_settings_are_refused(overrides, message):
    from app.config import Settings

    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **overrides)


def test_the_api_key_is_a_secret():
    from app.config import Settings

    s = Settings(_env_file=None, ai_api_key="sk-ant-very-secret")
    assert "sk-ant-very-secret" not in repr(s) and "sk-ant-very-secret" not in json.dumps(s.safe_summary())
    assert s.safe_summary()["ai_api_key_configured"] is True
