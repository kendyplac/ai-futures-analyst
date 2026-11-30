"""Shared helpers for the Stage 10 AI analyst tests: a scripted fake language model (no request ever leaves the
process), result builders, settings and seeding of the Stage 8 / 9 data from their REAL recorded fixtures."""

import json
import re
from datetime import UTC, datetime, timedelta

from app.ai_analyst.llm import LLMResult
from app.ai_analyst.pricing import Usage
from app.config import Settings
from app.macro.collector import MacroCollector
from app.macro.repository import MacroRepository
from app.news.collector import NewsCollector
from app.news.repository import NewsRepository
from tests import macro_helpers, news_helpers

NEWS_SEEN = news_helpers.T0  # 2026-11-28T00:00Z: the recorded news fixtures are collected then
MACRO_SEEN = macro_helpers.T0  # 2026-11-29T12:00Z
T_AI = datetime(2026, 11, 29, 13, 0, tzinfo=UTC)  # AI requests run then (past the wall clock is not allowed)
MODEL = "claude-opus-5-5"


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{"ai_enabled": True, "news_enabled": True, "macro_enabled": True, **overrides})


def seed_news(engine, s, at=NEWS_SEEN) -> None:
    NewsCollector(s, NewsRepository(engine), fetcher=news_helpers.FakeFetcher(), okx=news_helpers.FakeOkx(),
                  clock=lambda: at, sleep=lambda x: None, pacing_clock=iter(range(0, 10**6, 3)).__next__).collect()


def seed_macro(engine, s, at=MACRO_SEEN) -> None:
    MacroCollector(s, MacroRepository(engine), fetcher=macro_helpers.FakeFetcher(), clock=lambda: at).collect()


def ok(output: dict, usage: tuple = (1000, 200, 0, 0), model: str = MODEL, fallback: bool = False,
       by_model: list | None = None) -> LLMResult:
    u = Usage(*usage)
    return LLMResult("ok", output=output, model_served=model, stop_reason="end_turn", request_id="req_test",
                     fallback_used=fallback, usage=u, usage_by_model=by_model or [(model, u)])


def failed(status: str, category: str, message: str = "failed", usage: tuple | None = (800, 50, 0, 0)) -> LLMResult:
    u = Usage(*usage) if usage else Usage()
    return LLMResult(status, model_served=MODEL if usage else None, stop_reason=None, usage=u,
                     usage_by_model=[(MODEL, u)] if usage else [], error_category=category, error_message=message,
                     refusal_category="cyber" if status == "refused" else None)


def news_item_of(req) -> dict:
    return json.loads(re.search(r"<news_item>\n(.*)\n</news_item>", req.user, re.DOTALL).group(1))


def inputs_of(req) -> dict:
    return json.loads(re.search(r"<inputs>\n(.*)\n</inputs>", req.user, re.DOTALL).group(1))


def news_output(req, **overrides) -> dict:
    """A plausible classification: names BTC / ETH only when the title does (with the exact words)."""
    item = news_item_of(req)
    assets = [{"symbol": t, "evidence": t} for t in ("BTC", "ETH") if re.search(rf"\b{t}\b", item["title"])]
    return {"category": "other", "importance": "low", "market_wide": False, "assets": assets,
            "summary": "An official release was published.", "confidence": "medium", **overrides}


def commentary_output(**overrides) -> dict:
    return {"headline": "Inputs at as_of",
            "summary": "Most derivatives inputs report no data; the macro calendar lists the next FOMC meeting.",
            "observations": [{"component": "macro", "statement": "The next high-impact event is an FOMC meeting.",
                              "evidence": ["components.macro.data.next_high_impact_event.name"]}],
            "event_risks": ["FOMC Meeting"], "data_gaps": ["derivatives: no data"], "confidence": "medium",
            **overrides}


class FakeLLM:
    """Scripted model: ``script`` items (LLMResult, or callables of the request) are used in order, then
    ``default(request)``."""

    model = MODEL

    def __init__(self, script: list | None = None, default=None) -> None:
        self.script = list(script or [])
        self.default = default
        self.requests: list = []

    def complete(self, req):
        self.requests.append(req)
        if self.script:
            item = self.script.pop(0)
            return item(req) if callable(item) else item
        if self.default is not None:
            return self.default(req)
        return ok(news_output(req) if req.kind == "news_classification" else commentary_output())


class Clock:
    def __init__(self, start: datetime = T_AI, step: timedelta = timedelta(seconds=1)) -> None:
        self.now, self.step = start, step

    def __call__(self) -> datetime:
        value = self.now
        self.now += self.step
        return value
