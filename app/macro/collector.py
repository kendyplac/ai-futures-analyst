"""Macro calendar collection (Stage 9): one run fetches every due source once and stores what changed.
One-shot (nothing runs on import, nothing is scheduled); disabled unless ``AFA_MACRO_ENABLED=true``.

Per source, in isolation - a failing source never stops the others:
* skipped while backed off (``backoff_until``) or polled less than its minimum interval ago
  (max(source floor, ``macro_min_poll_seconds``));
* conditional GET through the shared feed fetcher (stored ETag / Last-Modified; 304 = unchanged), with the
  source's own accepted content types, the per-host rate limit, bounded retries and the response size cap;
* the calendar is parsed, normalised (invalid rows are counted by reason, never stored), ingested (new events,
  revisions, unlisting) and every new event is classified (rules ``RULES_VERSION``); the rate page's target range
  changes are attached to their FOMC meetings. Calendars run before value sources, so a run that fetches both
  attaches values to the events it just stored;
* failures (HTTP 403 / 429 / 451 / 5xx, timeouts, malformed or oversized responses) are reported with their
  category and recorded; after ``macro_max_consecutive_failures`` in a row - or a Retry-After longer than the
  retry budget - the source is backed off. Restrictions are reported, never worked around.
The run as a whole has a request budget (``macro_request_budget_per_run``) and a job timeout
(``macro_job_timeout_seconds``, honoured by every HTTP attempt and retry sleep). A database error stops the run.
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.derivatives.collecting import BudgetExhausted, RunLimits, run_with_timeout
from app.macro.analysis import RULES_VERSION, classify
from app.macro.normalize import normalize_calendar
from app.macro.parse import SourceFormatError, parse_calendar, parse_openmarket
from app.macro.repository import MacroRepository
from app.macro.sources import KINDS, SOURCES, Source
from app.market_data.cancellation import CancelToken, OperationCancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.news.fetch import FeedFetcher

logger = logging.getLogger(__name__)


class MacroCollectionDisabled(RuntimeError):
    """AFA_MACRO_ENABLED is false."""


def build_fetcher(settings: Any) -> FeedFetcher:
    return FeedFetcher(user_agent=settings.macro_user_agent, timeout_seconds=settings.macro_request_timeout_seconds,
                       max_bytes=settings.macro_max_response_bytes,
                       requests_per_minute_per_host=settings.macro_requests_per_minute_per_host,
                       max_retries=settings.macro_max_retries)


class MacroCollector:
    def __init__(self, settings: Any, repo: MacroRepository, *, fetcher: FeedFetcher | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._s = settings
        self._repo = repo
        self._fetcher = fetcher
        self._clock = clock

    def collect(self, source_ids: list[str] | None = None) -> dict[str, Any]:
        if not self._s.macro_enabled:
            raise MacroCollectionDisabled("macro collection is disabled (AFA_MACRO_ENABLED=false)")
        configured = list(self._s.macro_sources)
        chosen = configured if not source_ids else list(dict.fromkeys(source_ids))
        unknown = [s for s in chosen if s not in SOURCES]
        if unknown:
            raise ValueError(f"unknown sources {unknown}; known: {sorted(SOURCES)}")
        not_enabled = [s for s in chosen if s not in configured]
        if not_enabled:
            raise ValueError(f"sources not enabled in AFA_MACRO_SOURCES: {not_enabled}")
        chosen.sort(key=lambda s: KINDS.index(SOURCES[s].kind))  # calendars first (stable otherwise)
        started = self._clock()
        limits = RunLimits(self._s.macro_request_budget_per_run, max_failures=10**9)
        reports: list[dict[str, Any]] = []

        def run(_token: CancelToken) -> None:
            for source_id in chosen:
                reports.append(self._collect_one(SOURCES[source_id], limits))

        stopped = None
        try:
            run_with_timeout(self._s.macro_job_timeout_seconds, run)
        except OperationCancelled as exc:
            stopped = f"job_timeout({exc})"
        done = {r["source"] for r in reports}
        for source_id in chosen:
            if source_id not in done:
                reports.append({"source": source_id, "status": "not_attempted", "reason": stopped or limits.stopped})
        return {"started_at": started, "finished_at": self._clock(), "rules_version": RULES_VERSION,
                "requests": limits.requests, "request_budget": limits.budget, "stopped": stopped or limits.stopped,
                "sources": reports}

    # ------------------------------------------------------------------ one source

    def _collect_one(self, source: Source, limits: RunLimits) -> dict[str, Any]:
        now = self._clock()
        report: dict[str, Any] = {"source": source.id, "kind": source.kind, "status": None, "requests": 0}
        state = self._repo.state(source.id)
        backoff = state.get("backoff_until")
        if backoff is not None and backoff > now:
            return {**report, "status": "skipped_backoff", "backoff_until": backoff,
                    "last_error": state.get("last_error")}
        min_poll = max(source.min_poll_seconds, self._s.macro_min_poll_seconds)
        last = state.get("last_attempt_at")
        if last is not None and (now - last).total_seconds() < min_poll:
            return {**report, "status": "skipped_poll_interval", "next_allowed_at": last + timedelta(seconds=min_poll)}
        if self._fetcher is None:
            raise RuntimeError("no fetcher configured")
        try:
            limits.spend()
        except BudgetExhausted:
            return {**report, "status": "not_attempted", "reason": limits.stopped}
        try:
            res = self._fetcher.get(source.url, etag=state.get("etag"), last_modified=state.get("last_modified"),
                                    content_types=source.content_types)
            if res.not_modified:
                validators = {"etag": res.etag or state.get("etag"),
                              "last_modified": res.last_modified or state.get("last_modified")}
                self._repo.save_state(source.id, last_attempt_at=now, last_success_at=now,
                                      last_status="not_modified", last_http_status=304, last_error=None,
                                      consecutive_failures=0, backoff_until=None, **validators)
                return {**report, "requests": res.attempts, "http_status": 304, "status": "not_modified"}
            body = res.body or b""
            if source.kind == "fed_calendar_json":
                outcome = self._store_calendar(source, body)
            else:
                outcome = self._store_rates(source, body)
        except OperationCancelled:
            raise
        except (ExchangeError, SourceFormatError) as exc:
            return self._failed(source, state, report, exc, now)
        self._repo.save_state(source.id, last_attempt_at=now, last_success_at=now, last_status="ok",
                              last_http_status=res.status, last_error=None, consecutive_failures=0,
                              backoff_until=None, last_items_seen=outcome["entries"], etag=res.etag,
                              last_modified=res.last_modified)
        return {**report, "requests": res.attempts, "http_status": res.status, "status": "ok", **outcome}

    def _store_calendar(self, source: Source, body: bytes) -> dict[str, Any]:
        parsed = parse_calendar(body)
        events, invalid = normalize_calendar(parsed.entries, source.timezone)
        invalid.update(parsed.invalid)
        seen_at = self._clock()
        result = self._repo.ingest_calendar(source, events, seen_at=seen_at,
                                            unlist_min_fraction=self._s.macro_unlist_min_fraction)
        analyzed = self._repo.save_analyses([(event_id, classify(ev.name, ev.meta)) for event_id, ev in result.new_events],
                                            seen_at)
        return {"entries": len(parsed.entries), "invalid": dict(invalid), "invalid_total": sum(invalid.values()),
                "inserted": result.inserted, "revised": result.revised, "unchanged": result.unchanged,
                "unlisted": result.unlisted, "unlisting_skipped": result.unlisting_skipped,
                "duplicates_in_response": result.duplicates_in_response, "analyzed": analyzed}

    def _store_rates(self, source: Source, body: bytes) -> dict[str, Any]:
        changes, invalid = parse_openmarket(body)
        result = self._repo.attach_rate_changes(source, changes, seen_at=self._clock())
        return {"entries": len(changes), "invalid": dict(invalid), "invalid_total": sum(invalid.values()),
                "attached": result.attached, "unchanged": result.unchanged, "unmatched": len(result.unmatched),
                "unmatched_latest": result.unmatched[-10:]}

    def _failed(self, source: Source, state: dict[str, Any], report: dict[str, Any], exc: Exception,
                now: datetime) -> dict[str, Any]:
        if isinstance(exc, ExchangeError):
            category, http_status, detail = exc.category.value, exc.http_status, exc.detail
            requests = max(1, getattr(exc, "attempts", 1) or 1)
        else:
            category, http_status, detail = FailureCategory.MALFORMED_RESPONSE.value, None, str(exc)
            requests = 1
        failures = int(state.get("consecutive_failures") or 0) + 1
        retry_after = getattr(exc, "retry_after", None)
        backoff_until = None
        if failures >= self._s.macro_max_consecutive_failures:
            backoff_until = now + timedelta(seconds=self._s.macro_failure_backoff_seconds)
        if retry_after is not None:
            wait = now + timedelta(seconds=min(retry_after, 86400))
            backoff_until = max(backoff_until or wait, wait)
        message = f"{category}: {detail}" if detail else category
        self._repo.save_state(source.id, last_attempt_at=now, last_status="failed", last_http_status=http_status,
                              last_error=message[:200], consecutive_failures=failures, backoff_until=backoff_until)
        logger.warning("Macro source %s failed (%s); consecutive failures %d", source.id, message, failures)
        return {**report, "status": "failed", "requests": requests,
                "error": {"category": category, "http_status": http_status, "detail": detail or None,
                          "retry_after": retry_after},
                "consecutive_failures": failures, "backoff_until": backoff_until}


def reanalyze(repo: MacroRepository, *, at: datetime) -> dict[str, Any]:
    """Classify every stored event that has no analysis under the current rules version (database only)."""
    pending = repo.events_to_analyze(RULES_VERSION)
    saved = repo.save_analyses([(event_id, classify(name, meta or {})) for event_id, name, meta in pending], at)
    return {"rules_version": RULES_VERSION, "analyzed": saved, "already_analyzed": len(pending) - saved}
