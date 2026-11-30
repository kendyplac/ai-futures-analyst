"""Read side of the AI analyst (Stage 10): stored classifications, commentaries and model requests, and the
configuration / budget status. Shared by the API and the CLI (identical JSON). Reads the database only - it never
calls the model.

Everything is "as known at ``as_of``": a classification or commentary appears only once it was created (validated)
at or before ``as_of``; the Stage 8 rule analysis it is compared with is the one known at ``as_of``. Runs are
listed by their start time.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.ai_analyst.budget import Budget
from app.ai_analyst.llm import FALLBACK_BETA, PROVIDER
from app.ai_analyst.pricing import price_for, usd
from app.ai_analyst.prompts import COMMENTARY_PROMPT_VERSION, NEWS_PROMPT_VERSION
from app.ai_analyst.repository import AiRepository
from app.ai_analyst.schemas import LEVELS
from app.news.analysis import CATEGORIES as NEWS_CATEGORIES

KINDS = ("news_classification", "commentary")
RUN_STATUSES = ("ok", "invalid_output", "rejected", "refused", "truncated", "api_error")
AGREEMENT = ("agree", "disagree", "no_rule_analysis")
MAX_HOURS = 720

MEANING = ("Outputs of a language model, stored with the request that produced them and validated against a schema, "
           "a content guard (no trade instructions, price predictions or probabilities) and the inputs. They are "
           "descriptive context for a human, not signals, forecasts or recommendations; the analyst has no trading "
           "authority.")
LIMITATIONS = [
    ("A language model can be wrong even when its output passes every check; compare it with the deterministic "
     "Stage 8 / 9 results shown next to it."),
    "Confidence levels are the model's own qualitative self-assessment, not probabilities.",
    "Numbers written in free text are not machine-verified; evidence paths and quoted evidence are.",
    ("Outputs exist only for requests that were made (manually, within the cost limits); as_of reflects when the "
     "output was created, not the time of the news or inputs it describes."),
    ("Commentary is generated only for recent inputs: a model knows the world up to its training date and could "
     "otherwise use knowledge from after an old as_of."),
]


class ParamError(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


@dataclass(frozen=True, slots=True)
class ClassificationQuery:
    as_of: datetime
    hours: int = 72
    categories: tuple[str, ...] = ()
    importance: tuple[str, ...] = ()
    agreement: tuple[str, ...] = ()
    limit: int = 50
    offset: int = 0


def parse_list(text: str | None, allowed: Sequence[str], name: str) -> tuple[str, ...]:
    if text is None or not text.strip():
        return ()
    values = tuple(dict.fromkeys(v.strip().lower() for v in text.split(",") if v.strip()))
    bad = [v for v in values if v not in allowed]
    if bad:
        raise ParamError("invalid_parameter", f"unknown {name} {bad[:5]}; allowed: {list(allowed)}")
    return values


def check_bounds(*, hours: int, limit: int, offset: int, max_limit: int) -> None:
    if not 1 <= hours <= MAX_HOURS:
        raise ParamError("invalid_parameter", f"hours must be 1..{MAX_HOURS}")
    if not 1 <= limit <= max_limit or not 0 <= offset <= 10_000:
        raise ParamError("invalid_parameter", f"limit must be 1..{max_limit} and offset 0..10000")


# ------------------------------------------------------------------ classifications


def _agreement(ai_category: str, ai_assets: list[str], rule: dict[str, Any] | None) -> dict[str, Any]:
    if rule is None:
        return {"category": "no_rule_analysis", "assets_both": [], "assets_model_only": sorted(ai_assets),
                "assets_rules_only": []}
    ai, ru = set(ai_assets), set(rule["currencies"])
    return {"category": "agree" if rule["category"] == ai_category else "disagree", "assets_both": sorted(ai & ru),
            "assets_model_only": sorted(ai - ru), "assets_rules_only": sorted(ru - ai)}


def _classification_dicts(repo: AiRepository, rows: list[Any], as_of: datetime) -> list[dict[str, Any]]:
    context = repo.news_context([r.revision_id for r in rows])
    rules = repo.rule_analyses([r.revision_id for r in rows], as_of)
    current = repo.current_revisions(sorted({r.item_id for r in rows}), as_of)
    out = []
    for r in rows:
        ctx = context.get(r.revision_id, {})
        assets = [a["symbol"] for a in r.assets]
        rule = rules.get(r.revision_id)
        out.append({
            "id": r.id, "item_id": r.item_id, "revision_id": r.revision_id, "run_id": r.run_id,
            "created_at": r.created_at, "model": r.model, "prompt_version": r.prompt_version, "status": r.status,
            "news": {"source": ctx.get("source"), "publisher": ctx.get("publisher"), "title": ctx.get("title"),
                     "url": ctx.get("url"), "published_at": ctx.get("published_at"),
                     "revision": ctx.get("revision"), "revision_seen_at": ctx.get("revision_seen_at"),
                     "is_current_revision": current.get(r.item_id) == ctx.get("revision")},
            "classification": {"category": r.category, "importance": r.importance, "market_wide": r.market_wide,
                               "assets": r.assets, "summary": r.summary, "confidence": r.confidence,
                               "confidence_meaning": "the model's own qualitative self-assessment, not a probability"},
            "violations": r.violations,
            "rules": rule, "agreement": _agreement(r.category, assets, rule),
        })
    return out


def classifications_view(repo: AiRepository, settings: Any, q: ClassificationQuery) -> dict[str, Any]:
    check_bounds(hours=q.hours, limit=q.limit, offset=q.offset, max_limit=200)
    start = q.as_of - timedelta(hours=q.hours)
    rows = repo.classifications(as_of=q.as_of, start=start, max_items=settings.ai_max_query_items)
    if q.categories:
        rows = [r for r in rows if r.category in q.categories]
    if q.importance:
        rows = [r for r in rows if r.importance in q.importance]
    dicts = _classification_dicts(repo, rows, q.as_of)
    if q.agreement:
        dicts = [d for d in dicts if d["agreement"]["category"] in q.agreement]
    page = dicts[q.offset:q.offset + q.limit]
    return {"as_of": q.as_of, "window": {"start": start, "end": q.as_of, "hours": q.hours},
            "filters": {"categories": list(q.categories), "importance": list(q.importance),
                        "agreement": list(q.agreement)},
            "offset": q.offset, "limit": q.limit, "count": len(page), "total_matching": len(dicts),
            "next_offset": q.offset + q.limit if q.offset + q.limit < len(dicts) else None,
            "classifications": page, "meaning": MEANING, "limitations": LIMITATIONS}


def item_view(repo: AiRepository, settings: Any, item_id: int, as_of: datetime) -> dict[str, Any] | None:
    """Every classification of one news item known at ``as_of`` (all revisions, models and prompt versions)."""
    current = repo.current_revisions([item_id], as_of)
    if item_id not in current:
        return None  # the item itself is not known at as_of
    rows = repo.classifications(as_of=as_of, item_ids=[item_id], max_items=settings.ai_max_query_items)
    return {"as_of": as_of, "item_id": item_id, "current_revision": current[item_id],
            "classifications": _classification_dicts(repo, rows, as_of), "meaning": MEANING,
            "limitations": LIMITATIONS}


# ------------------------------------------------------------------ commentary


def commentary_view(repo: AiRepository, settings: Any, *, exchange: str, symbol: str, as_of: datetime,
                    history: int = 10) -> dict[str, Any]:
    if not 1 <= history <= 50:
        raise ParamError("invalid_parameter", "history must be 1..50")
    rows = repo.commentaries(exchange=exchange, symbol=symbol, as_of=as_of, limit=history)
    latest = None
    if rows:
        c = rows[0]
        latest = {"id": c.id, "run_id": c.run_id, "created_at": c.created_at, "input_as_of": c.input_as_of,
                  "age_seconds": (as_of - c.created_at).total_seconds(), "model": c.model,
                  "prompt_version": c.prompt_version, "status": c.status, "output": c.output,
                  "violations": c.violations, "system_data_gaps": c.system_data_gaps, "input_hash": c.input_hash,
                  "input_snapshot": c.input_snapshot}
    return {"as_of": as_of, "exchange": exchange, "symbol": symbol, "latest": latest,
            "history": [{"id": c.id, "created_at": c.created_at, "input_as_of": c.input_as_of, "status": c.status,
                         "model": c.model, "headline": (c.output or {}).get("headline")} for c in rows],
            "meaning": MEANING, "limitations": LIMITATIONS}


# ------------------------------------------------------------------ runs and status


def _run_dict(r: Any) -> dict[str, Any]:
    return {"id": r.id, "kind": r.kind, "subject": r.subject, "provider": r.provider,
            "model_requested": r.model_requested, "model_served": r.model_served, "fallback_used": r.fallback_used,
            "prompt_version": r.prompt_version, "input_hash": r.input_hash, "input_chars": r.input_chars,
            "started_at": r.started_at, "finished_at": r.finished_at, "status": r.status,
            "error": None if r.error_category is None else {"category": r.error_category, "message": r.error_message},
            "request_id": r.request_id, "stop_reason": r.stop_reason, "refusal_category": r.refusal_category,
            "usage": {"input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
                      "cache_creation_input_tokens": r.cache_creation_input_tokens,
                      "cache_read_input_tokens": r.cache_read_input_tokens},
            "estimated_cost_usd": usd(r.estimated_cost_micro_usd), "cost_basis": r.cost_basis}


def runs_view(repo: AiRepository, settings: Any, *, as_of: datetime, hours: int = 24, kinds: tuple[str, ...] = (),
              statuses: tuple[str, ...] = (), limit: int = 100, offset: int = 0) -> dict[str, Any]:
    check_bounds(hours=hours, limit=limit, offset=offset, max_limit=500)
    start = as_of - timedelta(hours=hours)
    rows, total = repo.runs(as_of=as_of, start=start, kinds=kinds, statuses=statuses, limit=limit, offset=offset)
    return {"as_of": as_of, "window": {"start": start, "end": as_of, "hours": hours},
            "filters": {"kinds": list(kinds), "statuses": list(statuses)}, "offset": offset, "limit": limit,
            "count": len(rows), "total_matching": total,
            "next_offset": offset + limit if offset + limit < total else None,
            "runs": [_run_dict(r) for r in rows],
            "cost_note": "estimated from reported tokens and list prices (app.ai_analyst.pricing); not an invoice"}


def status_view(repo: AiRepository, settings: Any, *, now: datetime) -> dict[str, Any]:
    """The configuration, the CURRENT 24-hour budget use and whether credentials are configured (names only)."""
    (inp, out), basis = price_for(settings.ai_model, settings)
    sdk_env = [name for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") if os.environ.get(name)]
    return {"now": now, "enabled": settings.ai_enabled, "scheduled": False, "trading_authority": False,
            "provider": PROVIDER, "model": settings.ai_model,
            "price_usd_per_mtok": {"input": str(inp), "output": str(out), "basis": basis},
            "credentials": {"AFA_AI_API_KEY": settings.ai_api_key is not None, "sdk_environment": sdk_env},
            "refusal_fallback": {"enabled": settings.ai_refusal_fallback, "beta": FALLBACK_BETA,
                                 "fallbacks": "default"},
            "requests": {"news": {"prompt_version": NEWS_PROMPT_VERSION, "effort": settings.ai_effort_news,
                                  "max_output_tokens": settings.ai_max_output_tokens_news,
                                  "max_items_per_run": settings.ai_news_max_items_per_run,
                                  "max_age_hours": settings.ai_news_max_age_hours},
                         "commentary": {"prompt_version": COMMENTARY_PROMPT_VERSION,
                                        "effort": settings.ai_effort_commentary,
                                        "max_output_tokens": settings.ai_max_output_tokens_commentary,
                                        "max_as_of_age_seconds": settings.ai_commentary_max_as_of_age_seconds}},
            "limits": {"max_input_chars": settings.ai_max_input_chars,
                       "request_timeout_seconds": settings.ai_request_timeout_seconds,
                       "max_retries": settings.ai_max_retries},
            "budget": Budget(settings, repo, now).status(), "stored": repo.counts(),
            "vocabularies": {"news_categories": list(NEWS_CATEGORIES), "levels": list(LEVELS), "kinds": list(KINDS),
                             "run_statuses": list(RUN_STATUSES), "agreement": list(AGREEMENT)}}
