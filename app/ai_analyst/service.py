"""The two AI analyst jobs (Stage 10): news classification and instrument commentary. One-shot, run by the CLI;
nothing is scheduled, nothing runs on import, and every model request needs ``AFA_AI_ENABLED=true`` (``dry_run``
builds the exact requests without sending them and needs neither the flag nor credentials).

Every request goes through the same path: build (versioned prompt, deterministic input, input hash) -> admit
(``budget.py``: run, size, daily token and cost limits) -> send (``llm.py``) -> schema-validate -> content guard
(``guard.py``) -> evidence checks (``validate.py``) -> store the run and, if valid, the output (one transaction).
A failing request is recorded with its category and never stops the other items of a run.

Inputs are point-in-time:
* a news revision is classified as stored (title + short summary, Stage 8); its classification becomes known
  when the model has answered (``created_at``), never earlier;
* a commentary is built from the Stage 7.5 derivatives overview, the Stage 8 news summary and the Stage 9 macro
  risk, each computed with the SAME ``as_of`` by their own views (the Stage 5 analysis engine has no ``as_of``
  and is not used). Each component is isolated: a failure becomes an ``error`` component and a data gap. Only an
  ``as_of`` at most ``AFA_AI_COMMENTARY_MAX_AS_OF_AGE_SECONDS`` old is accepted: a language model knows the world
  up to its training date, so a commentary "as of" an older moment could use knowledge from after it.
"""

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.ai_analyst import guard, validate
from app.ai_analyst.budget import Budget, estimate_input_tokens
from app.ai_analyst.llm import (
    FATAL_ERRORS,
    NOT_SENT_ERRORS,
    PROVIDER,
    LLMRequest,
    LLMResult,
    request_body,
)
from app.ai_analyst.pricing import estimate_micro_usd, usd
from app.ai_analyst.prompts import (
    COMMENTARY_PROMPT_VERSION,
    COMMENTARY_SYSTEM,
    NEWS_PROMPT_VERSION,
    NEWS_SYSTEM,
    commentary_user_message,
    input_hash,
    news_user_message,
)
from app.ai_analyst.repository import AiRepository
from app.ai_analyst.schemas import (
    COMPONENTS,
    CommentaryOutput,
    NewsClassificationOutput,
)

logger = logging.getLogger(__name__)

DERIVATIVE_COMPONENTS = ("funding", "open_interest", "long_short", "liquidations", "price")
_DROP_KEYS = frozenset({"meaning", "limitations", "payment_convention_reference"})
_USDT_SWAP = re.compile(r"[A-Z0-9]{1,30}-USDT-SWAP")


class AiDisabled(RuntimeError):
    """AFA_AI_ENABLED is false."""


class InvalidRequest(ValueError):
    def __init__(self, category: str, message: str) -> None:
        super().__init__(message)
        self.category = category


# ------------------------------------------------------------------ shared request path


def _cost(settings: Any, result: LLMResult) -> tuple[int | None, str | None]:
    total, bases = None, []
    for model, usage in result.usage_by_model:
        micro, basis = estimate_micro_usd(usage, model, settings)
        if micro is not None:
            total = (total or 0) + micro
            bases.append(basis)
    return total, ("; ".join(dict.fromkeys(bases))[:160] if bases else None)


def _run_row(settings: Any, req: LLMRequest, prompt_version: str, digest: str, started: datetime, finished: datetime,
             result: LLMResult, status: str, error_category: str | None, error_message: str | None) -> dict[str, Any]:
    cost, basis = _cost(settings, result)
    u = result.usage
    return {"kind": req.kind, "subject": req.subject, "provider": PROVIDER, "model_requested": settings.ai_model,
            "model_served": result.model_served, "prompt_version": prompt_version, "input_hash": digest,
            "input_chars": req.input_chars, "started_at": started, "finished_at": finished, "status": status,
            "error_category": error_category, "error_message": (error_message or None) and error_message[:200],
            "request_id": (result.request_id or None) and result.request_id[:128], "stop_reason": result.stop_reason,
            "refusal_category": result.refusal_category, "fallback_used": result.fallback_used,
            "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
            "cache_creation_input_tokens": u.cache_creation_input_tokens,
            "cache_read_input_tokens": u.cache_read_input_tokens, "estimated_cost_micro_usd": cost, "cost_basis": basis}


def _execute(settings: Any, repo: AiRepository, llm: Any, budget: Budget, clock: Callable[[], datetime],
             req: LLMRequest, prompt_version: str,
             finish: Callable[[dict[str, Any], datetime], tuple[str, dict[str, Any] | None, list[dict[str, Any]],
                                                                 str | None]],
             store: Callable[[dict[str, Any], dict[str, Any], datetime, str, list[dict[str, Any]]], dict[str, Any]],
             ) -> dict[str, Any]:
    """Admit, send, validate and store one request. ``finish(output, created_at)`` returns (output status
    ``valid``/``partial``/``rejected``/``invalid_output``, validated output, violations, error message);
    ``store(...)`` returns the keyword arguments of the stored output row."""
    report: dict[str, Any] = {"subject": req.subject, "kind": req.kind, "input_chars": req.input_chars}
    ok, reason = budget.admit(input_chars=req.input_chars, max_tokens=req.max_tokens)
    if not ok:
        return {**report, "status": "not_sent_budget", "reason": reason}
    budget.spent()
    digest = input_hash(req.system, req.user)
    started = clock()
    result = llm.complete(req)
    finished = clock()
    if result.status == "api_error" and result.error_category in NOT_SENT_ERRORS:
        return {**report, "status": "not_sent", "run_id": None, "output_id": None,
                "error": {"category": result.error_category, "message": result.error_message}}
    status, output, violations, message = result.status, None, [], result.error_message
    error_category = result.error_category
    if result.status == "ok":
        found = guard.check(result.output or {})
        if found:
            status, error_category = "rejected", "content_guard"
            message = "; ".join(f"{v['field']}: {v['rule']} ({v['match']})" for v in found)
            violations = found
        else:
            out_status, output, violations, msg = finish(result.output or {}, finished)
            if out_status in ("valid", "partial"):
                status = "ok"
            else:
                status, error_category, message, output = out_status, "evidence_check", msg, None
    run = _run_row(settings, req, prompt_version, digest, started, finished, result, status, error_category, message)
    kwargs = None
    if status == "ok" and output is not None:
        kwargs = store(run, output, finished, "partial" if violations else "valid", violations)
    run_id, output_id = repo.save(run, **(kwargs or {}))  # a database error stops the run
    cost = run["estimated_cost_micro_usd"]
    return {**report, "status": status if status != "ok" else ("partial" if violations else "ok"), "run_id": run_id,
            "output_id": output_id, "model_served": result.model_served, "fallback_used": result.fallback_used,
            "error": None if status == "ok" else {"category": error_category, "message": message},
            "violations": violations, "usage": result.usage.as_dict(), "estimated_cost_usd": usd(cost)}


def _dry(settings: Any, req: LLMRequest, prompt_version: str) -> dict[str, Any]:
    return {"subject": req.subject, "kind": req.kind, "status": "dry_run", "prompt_version": prompt_version,
            "input_chars": req.input_chars, "input_hash": input_hash(req.system, req.user),
            "estimated_input_tokens_upper": estimate_input_tokens(req.input_chars),
            "request": request_body(req, model=settings.ai_model, fallback=settings.ai_refusal_fallback)}


# ------------------------------------------------------------------ news classification


def news_request(settings: Any, revision: Any, item: Any) -> LLMRequest:
    payload = {"source": item.source, "publisher": item.publisher, "title": revision.title,
               "summary": revision.summary, "published_at": item.published_at.isoformat() if item.published_at else None,
               "first_seen_at": item.first_seen_at.isoformat()}
    return LLMRequest("news_classification", f"news_revision:{revision.id}", NEWS_SYSTEM, news_user_message(payload),
                      NewsClassificationOutput, settings.ai_max_output_tokens_news, settings.ai_effort_news)


def classify_news(settings: Any, repo: AiRepository, llm: Any, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                  limit: int | None = None, dry_run: bool = False) -> dict[str, Any]:
    if not dry_run and not settings.ai_enabled:
        raise AiDisabled("AI requests are disabled (AFA_AI_ENABLED=false)")
    now = clock()
    cap = settings.ai_news_max_items_per_run if limit is None else min(limit, settings.ai_news_max_items_per_run)
    if cap < 1:
        raise InvalidRequest("invalid_parameter", "limit must be >= 1")
    since = now - timedelta(hours=settings.ai_news_max_age_hours)
    candidates = repo.news_revisions_to_classify(since=since, prompt_version=NEWS_PROMPT_VERSION,
                                                 model=settings.ai_model, limit=cap)
    budget = Budget(settings, repo, now)
    items: list[dict[str, Any]] = []
    stopped = None
    for revision, item in candidates:
        req = news_request(settings, revision, item)
        ids = {"item_id": item.id, "revision_id": revision.id}
        if dry_run:
            items.append({**_dry(settings, req, NEWS_PROMPT_VERSION), **ids})
            continue
        if stopped:
            items.append({"subject": req.subject, "kind": req.kind, "status": "not_attempted", "reason": stopped,
                          **ids})
            continue

        def finish(output: dict[str, Any], created: datetime, rev: Any = revision) -> tuple:
            checked, violations = validate.check_news(output, title=rev.title, summary=rev.summary)
            return ("partial" if violations else "valid"), checked, violations, None

        def store(run: dict[str, Any], output: dict[str, Any], created: datetime, status: str,
                  violations: list[dict[str, Any]], rev: Any = revision, it: Any = item) -> dict[str, Any]:
            return {"classification": {
                "item_id": it.id, "revision_id": rev.id, "prompt_version": NEWS_PROMPT_VERSION,
                "model": settings.ai_model, "created_at": created, "status": status, "category": output["category"],
                "importance": output["importance"], "market_wide": output["market_wide"],
                "confidence": output["confidence"], "summary": output["summary"], "assets": output["assets"],
                "violations": violations}}

        result = {**_execute(settings, repo, llm, budget, clock, req, NEWS_PROMPT_VERSION, finish, store), **ids}
        items.append(result)
        if result["status"] == "not_sent_budget":
            stopped = result["reason"]
        elif (result.get("error") or {}).get("category") in FATAL_ERRORS:
            stopped = f"{result['error']['category']}: {result['error']['message']}"
    return {"started_at": now, "finished_at": clock(), "job": "classify_news", "dry_run": dry_run,
            "model": settings.ai_model, "prompt_version": NEWS_PROMPT_VERSION, "window_start": since,
            "candidates": len(candidates), "items": items, "stopped": stopped,
            "budget": None if dry_run else budget.status()}


# ------------------------------------------------------------------ commentary


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in _DROP_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def _component_error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, SQLAlchemyError):
        category = "database_error"
    elif isinstance(exc, ValueError):
        category = "invalid_parameter"
    else:
        category = "internal_error"
    return {"status": "error", "error": {"category": category, "message": f"{type(exc).__name__}: {exc}"[:200]},
            "data": None}


def build_inputs(engine: Any, settings: Any, *, exchange: str, symbol: str, as_of: datetime,
                 timeframe: str = "1H") -> dict[str, Any]:
    """The commentary input snapshot: each component computed by its own view at ``as_of``, isolated."""
    from app.derivatives.api import exact_json
    from app.derivatives.horizon_views import overview_view
    from app.derivatives.repository import DerivativesRepository
    from app.macro.repository import MacroRepository
    from app.macro.views import risk_view
    from app.market_data.repository import CandleRepository
    from app.news.repository import NewsRepository
    from app.news.views import instrument_summary_view

    components: dict[str, Any] = {}
    try:
        overview = exact_json(overview_view(DerivativesRepository(engine), CandleRepository(engine), settings,
                                            exchange=exchange, symbol=symbol, as_of=as_of, timeframe=timeframe))
        for name in DERIVATIVE_COMPONENTS:
            c = overview["components"][name]
            if c["outcome"] != "available":
                components[name] = {"status": "error", "error": c["error"], "data": None}
                continue
            analytics = c["analytics"]
            components[name] = {"status": "available", "error": None, "data": _strip({
                "parameters": c["parameters"], "horizon_statuses": c["horizon_statuses"],
                "series": analytics.get("series"), "results": analytics.get("results")})}
    except Exception as exc:  # noqa: BLE001 - isolated: the other components still count
        for name in DERIVATIVE_COMPONENTS:
            components[name] = _component_error(exc)
    try:
        currency = symbol.split("-")[0]
        news = exact_json(instrument_summary_view(NewsRepository(engine), settings, exchange=exchange, symbol=symbol,
                                                  currency=currency, as_of=as_of))
        components["news"] = {"status": "available", "error": None,
                              "data": _strip({"currency": news["currency"], "windows": news["windows"]})}
    except Exception as exc:  # noqa: BLE001 - isolated
        components["news"] = _component_error(exc)
    try:
        risk = exact_json(risk_view(MacroRepository(engine), settings, as_of=as_of))
        active = [{"name": e["name"], "importance": e["importance"], "category": e.get("category"),
                   "scheduled_at": e["scheduled_at"], "status": e["status"], "phase": e["risk"]["phase"],
                   "minutes_until": e["risk"]["minutes_until"], "market_risk": e["risk"]["market_risk"],
                   "crypto_volatility_risk": e["risk"]["crypto_volatility_risk"], "market_wide": e["market_wide"]}
                  for e in risk["active_events"]]
        components["macro"] = {"status": "available", "error": None, "data": {
            "contract_version": risk["contract_version"],
            "market_wide_risk": {k: risk["market_wide_risk"][k] for k in ("score", "level", "basis")},
            "crypto_volatility_risk": {k: risk["crypto_volatility_risk"][k] for k in ("score", "level", "basis")},
            "direction": risk["direction"], "active_events": active,
            "next_high_impact_event": risk["next_high_impact_event"],
            "coverage": {k: risk["coverage"][k] for k in ("status", "basis", "events_known", "horizon_end")}}}
    except Exception as exc:  # noqa: BLE001 - isolated
        components["macro"] = _component_error(exc)
    snapshot = {"instrument": {"exchange": exchange, "symbol": symbol, "as_of": as_of.isoformat(),
                               "timeframe": timeframe},
                "components": {name: components[name] for name in COMPONENTS}}
    snapshot["system_data_gaps"] = data_gaps(snapshot)
    return snapshot


def data_gaps(snapshot: dict[str, Any]) -> list[str]:
    """Gaps found deterministically (never left to the model): components in error, horizons not OK, no calendar."""
    gaps = []
    for name, comp in snapshot["components"].items():
        if comp["status"] != "available":
            gaps.append(f"{name}: unavailable ({comp['error']['category']})")
            continue
        data = comp["data"] or {}
        for horizon, status in sorted((data.get("horizon_statuses") or {}).items()):
            if status != "OK":
                gaps.append(f"{name} {horizon}: {status}")
        if name == "macro" and data["coverage"]["status"] != "OK":
            gaps.append(f"macro: calendar coverage {data['coverage']['status']}")
    return gaps


def usable(snapshot: dict[str, Any]) -> bool:
    """At least one input carries information: an OK derivatives horizon, a news item, or a covered calendar."""
    comps = snapshot["components"]
    if any(c["status"] == "available" and "OK" in (c["data"].get("horizon_statuses") or {}).values()
           for name, c in comps.items() if name in DERIVATIVE_COMPONENTS):
        return True
    news = comps["news"]
    if news["status"] == "available" and (news["data"]["windows"].get("24h") or {}).get("items"):
        return True
    macro = comps["macro"]
    return macro["status"] == "available" and macro["data"]["coverage"]["status"] == "OK"


def check_commentary_request(settings: Any, *, exchange: str, symbol: str, timeframe: str, as_of: datetime,
                             now: datetime) -> None:
    from app.market_data.okx import OkxSwapAdapter

    if exchange != "okx":
        raise InvalidRequest("invalid_parameter", "exchange must be okx")
    if not _USDT_SWAP.fullmatch(symbol):
        raise InvalidRequest("invalid_symbol", "symbol must be an OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    if timeframe not in OkxSwapAdapter.OI_HISTORY_PERIODS:
        raise InvalidRequest("invalid_timeframe",
                             f"timeframe must be one of {list(OkxSwapAdapter.OI_HISTORY_PERIODS)}")
    if as_of.tzinfo is None:
        raise InvalidRequest("invalid_as_of", "as_of needs a timezone")
    if as_of > now:
        raise InvalidRequest("invalid_as_of", "as_of cannot be in the future")
    if (now - as_of).total_seconds() > settings.ai_commentary_max_as_of_age_seconds:
        raise InvalidRequest("invalid_as_of", (
            f"as_of is more than {settings.ai_commentary_max_as_of_age_seconds} s old: a language model may know "
            "what happened after it (look-ahead), so commentary is only generated for recent inputs"))


def generate_commentary(settings: Any, engine: Any, repo: AiRepository, llm: Any, *, symbol: str,
                        exchange: str = "okx", timeframe: str = "1H", as_of: datetime | None = None,
                        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                        dry_run: bool = False) -> dict[str, Any]:
    if not dry_run and not settings.ai_enabled:
        raise AiDisabled("AI requests are disabled (AFA_AI_ENABLED=false)")
    now = clock()
    as_of = now if as_of is None else as_of
    symbol = symbol.strip().upper()
    check_commentary_request(settings, exchange=exchange, symbol=symbol, timeframe=timeframe, as_of=as_of, now=now)
    as_of = as_of.astimezone(UTC)
    snapshot = build_inputs(engine, settings, exchange=exchange, symbol=symbol, as_of=as_of, timeframe=timeframe)
    head = {"started_at": now, "job": "commentary", "dry_run": dry_run, "model": settings.ai_model,
            "prompt_version": COMMENTARY_PROMPT_VERSION, "exchange": exchange, "symbol": symbol, "as_of": as_of,
            "timeframe": timeframe, "system_data_gaps": snapshot["system_data_gaps"],
            "components": {k: v["status"] for k, v in snapshot["components"].items()}}
    if not usable(snapshot):
        return {**head, "finished_at": clock(), "status": "insufficient_data", "item": None,
                "reason": "no input carries information at as_of (see system_data_gaps): no request was sent"}
    req = LLMRequest("commentary", f"{exchange}:{symbol}", COMMENTARY_SYSTEM, commentary_user_message(snapshot),
                     CommentaryOutput, settings.ai_max_output_tokens_commentary, settings.ai_effort_commentary)
    if dry_run:
        return {**head, "finished_at": clock(), "status": "dry_run", "item": _dry(settings, req, COMMENTARY_PROMPT_VERSION),
                "input_snapshot": snapshot}
    budget = Budget(settings, repo, now)

    def finish(output: dict[str, Any], created: datetime) -> tuple:
        checked, violations = validate.check_commentary(output, snapshot)
        if checked is None:
            return "invalid_output", None, violations, "no observation is supported by the inputs"
        return ("partial" if violations else "valid"), checked, violations, None

    def store(run: dict[str, Any], output: dict[str, Any], created: datetime, status: str,
              violations: list[dict[str, Any]]) -> dict[str, Any]:
        return {"commentary": {
            "exchange": exchange, "symbol": symbol, "input_as_of": as_of, "created_at": created,
            "prompt_version": COMMENTARY_PROMPT_VERSION, "model": settings.ai_model, "status": status,
            "input_hash": run["input_hash"], "input_snapshot": snapshot, "output": output, "violations": violations,
            "system_data_gaps": snapshot["system_data_gaps"]}}

    item = _execute(settings, repo, llm, budget, clock, req, COMMENTARY_PROMPT_VERSION, finish, store)
    return {**head, "finished_at": clock(), "status": item["status"], "item": item, "budget": budget.status()}
