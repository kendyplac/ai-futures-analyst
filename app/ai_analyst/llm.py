"""The language-model client of the AI analyst (Stage 10): one request, one validated result. Official Anthropic
Python SDK (``anthropic``), Messages API.

Every request:
* asks for JSON in the output schema (structured outputs: ``output_config.format`` with the schema of the Pydantic
  model, transformed by the SDK's ``transform_schema``); the answer is validated again with Pydantic here - the
  provider does not enforce lengths and counts;
* sets ``output_config.effort`` (classification ``low``, commentary ``medium`` by default) and leaves thinking at the
  model's default (adaptive on current models);
* puts the stable instructions in a cached system block and the data in the user message;
* opts into the server-side refusal fallback (beta ``server-side-fallback-2026-07-01``, ``fallbacks: "default"``) unless
  ``AFA_AI_REFUSAL_FALLBACK=false``: if the requested model declines, the API re-runs the request on a fallback model;
  the served model is recorded and priced;
* is bounded by ``max_tokens``, a timeout and the SDK's own retries (429, 5xx, connection errors).
Results are never raised: every outcome is an ``LLMResult`` with a status (``ok``, ``invalid_output``, ``refused``,
``truncated``, ``api_error``), the token usage and the request id. The API key is never logged or returned.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from app.ai_analyst.pricing import Usage

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
PROVIDER = "anthropic"
# errors that would repeat for every request of a job: the job stops at the first one
FATAL_ERRORS = frozenset({"credentials_missing", "authentication_error", "permission_error", "not_found",
                          "billing_error"})
NOT_SENT_ERRORS = frozenset({"credentials_missing"})  # nothing reached the provider: no run is recorded


@dataclass(frozen=True, slots=True)
class LLMRequest:
    kind: str  # "news_classification" | "commentary"
    subject: str
    system: str
    user: str
    output_model: type[BaseModel]
    max_tokens: int
    effort: str

    @property
    def input_chars(self) -> int:
        return len(self.system) + len(self.user)


@dataclass
class LLMResult:
    status: str  # ok | invalid_output | refused | truncated | api_error
    output: dict[str, Any] | None = None  # the validated output (model_dump), only with status "ok"
    model_served: str | None = None
    stop_reason: str | None = None
    refusal_category: str | None = None
    request_id: str | None = None
    fallback_used: bool = False
    usage: Usage = field(default_factory=Usage)
    usage_by_model: list[tuple[str | None, Usage]] = field(default_factory=list)  # for pricing (fallbacks)
    error_category: str | None = None
    error_message: str | None = None


def _usage(raw: Any) -> Usage:
    if raw is None:
        return Usage()
    return Usage(getattr(raw, "input_tokens", None), getattr(raw, "output_tokens", None),
                 getattr(raw, "cache_creation_input_tokens", None), getattr(raw, "cache_read_input_tokens", None))


def _error(exc: Exception) -> tuple[str, str]:
    import anthropic

    status = getattr(exc, "status_code", None)
    if isinstance(exc, TypeError) and "authentication" in str(exc).lower():
        return "credentials_missing", ("no Anthropic credentials: set AFA_AI_API_KEY (or the SDK's ANTHROPIC_API_KEY); "
                                       "nothing was sent")
    ordered: tuple[tuple[type[Exception], str], ...] = (
        (anthropic.APITimeoutError, "timeout"),
        (anthropic.APIConnectionError, "connection_error"),
        (anthropic.AuthenticationError, "authentication_error"),
        (anthropic.PermissionDeniedError, "permission_error"),
        (anthropic.NotFoundError, "not_found"),
        (anthropic.PaymentRequiredError, "billing_error"),
        (anthropic.RateLimitError, "rate_limited"),
        (anthropic.BadRequestError, "bad_request"),
        (anthropic.InternalServerError, "server_error"),
    )
    category = next((name for cls, name in ordered if isinstance(exc, cls)), None)
    if category is None:
        if isinstance(exc, anthropic.APIStatusError):
            category = "server_error" if (status or 0) >= 500 else f"http_{status}"
        else:
            category = "client_error"
    detail = getattr(exc, "message", None) or type(exc).__name__
    text = f"{type(exc).__name__}" + (f" ({status})" if status else "") + f": {detail}"
    return category, text[:200]


def request_body(req: LLMRequest, *, model: str, fallback: bool) -> dict[str, Any]:
    """The Messages API request for ``req`` (keyword arguments of ``client.beta.messages.create``). Needs no
    credentials: ``--dry-run`` prints it without sending anything."""
    from anthropic import transform_schema

    body: dict[str, Any] = {
        "model": model,
        "max_tokens": req.max_tokens,
        "system": [{"type": "text", "text": req.system, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": req.user}],
        "output_config": {"effort": req.effort,
                          "format": {"type": "json_schema", "schema": transform_schema(req.output_model)}},
    }
    if fallback:
        body["betas"] = [FALLBACK_BETA]
        body["fallbacks"] = "default"
    return body


class AnthropicLLM:
    """``complete(request) -> LLMResult``; ``request_body(request)`` is what would be sent (used by --dry-run)."""

    provider = PROVIDER

    def __init__(self, settings: Any, *, client: Any = None) -> None:
        self._model = settings.ai_model
        self._fallback = bool(settings.ai_refusal_fallback)
        if client is None:
            import anthropic

            kwargs: dict[str, Any] = {"timeout": settings.ai_request_timeout_seconds,
                                      "max_retries": settings.ai_max_retries}
            if settings.ai_api_key is not None:
                kwargs["api_key"] = settings.ai_api_key.get_secret_value()
            client = anthropic.Anthropic(**kwargs)  # without a key: the SDK's own credential resolution
        self._client = client

    @property
    def model(self) -> str:
        return self._model

    def request_body(self, req: LLMRequest) -> dict[str, Any]:
        return request_body(req, model=self._model, fallback=self._fallback)

    def complete(self, req: LLMRequest) -> LLMResult:
        try:
            response = self._client.beta.messages.create(**self.request_body(req))
        except Exception as exc:  # noqa: BLE001 - mapped to a category; one failing request never stops a run
            category, message = _error(exc)
            logger.warning("AI request %s failed: %s", req.subject, category)
            return LLMResult("api_error", error_category=category, error_message=message)
        return self._result(req, response)

    def _result(self, req: LLMRequest, response: Any) -> LLMResult:
        usage = _usage(getattr(response, "usage", None))
        iterations = getattr(getattr(response, "usage", None), "iterations", None) or []
        by_model = [(getattr(it, "model", None) or response.model, _usage(it)) for it in iterations
                    if getattr(it, "input_tokens", None) is not None]
        content = list(getattr(response, "content", None) or [])
        fallback = any(getattr(b, "type", None) == "fallback" for b in content) or any(
            getattr(it, "type", None) == "fallback_message" for it in iterations)
        stop = getattr(response, "stop_reason", None)
        details = getattr(response, "stop_details", None)
        result = LLMResult("ok", model_served=getattr(response, "model", None), stop_reason=stop,
                           request_id=getattr(response, "_request_id", None), fallback_used=fallback, usage=usage,
                           usage_by_model=by_model or [(getattr(response, "model", None), usage)])
        if stop == "refusal":
            result.status, result.refusal_category = "refused", getattr(details, "category", None)
            result.error_category, result.error_message = "refusal", "the model declined the request"
            return result
        if stop == "max_tokens":
            result.status, result.error_category = "truncated", "max_tokens"
            result.error_message = f"the output reached max_tokens ({req.max_tokens}) and is incomplete"
            return result
        text = "".join(getattr(b, "text", "") for b in content if getattr(b, "type", None) == "text")
        try:
            parsed = req.output_model.model_validate_json(text)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            where = ".".join(str(p) for p in first.get("loc", ()))
            result.status, result.error_category = "invalid_output", "schema_validation"
            result.error_message = f"{where or 'output'}: {first.get('msg', 'invalid')}"[:200]
            return result
        result.output = parsed.model_dump(mode="json")
        return result


LLMFactory = Callable[[Any], Any]


def default_factory(settings: Any) -> AnthropicLLM:
    return AnthropicLLM(settings)
