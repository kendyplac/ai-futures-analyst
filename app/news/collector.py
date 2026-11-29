"""News collection (Stage 8): one run fetches every due source once, stores new items / revisions and
analyses them. One-shot (nothing runs on import, nothing is scheduled); disabled unless
``AFA_NEWS_ENABLED=true``.

Per source, in isolation - a failing source never stops the others:
* skipped while backed off (``backoff_until``) or polled less than its minimum interval ago
  (max(source floor, ``news_min_poll_seconds``));
* RSS: conditional GET (stored ETag / Last-Modified; 304 = unchanged). OKX announcements: up to
  ``news_okx_announcement_max_pages`` pages, stopping at the first page that holds an already-known item,
  paced at most 1 request per 2 s (documented limit 5 per 2 s). OKX system status: one request (documented
  limit 1 per 5 s; the source floor is 300 s);
* entries are normalised and validated (invalid ones are counted by reason, never stored), capped at
  ``news_max_items_per_source``, ingested, and every new revision is analysed (rules ``RULES_VERSION``);
* failures (HTTP 403 / 429 / 451 / 5xx, timeouts, malformed or oversized responses) are reported with their
  category and recorded; after ``news_max_consecutive_failures`` in a row - or a Retry-After longer than the
  retry budget - the source is backed off. Restrictions are reported, never worked around.
The run as a whole has a request budget (``news_request_budget_per_run``) and a job timeout
(``news_job_timeout_seconds``, honoured by every HTTP attempt and retry sleep). A database error stops the run.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from app.derivatives.collecting import BudgetExhausted, RunLimits, run_with_timeout
from app.market_data.cancellation import CancelToken, OperationCancelled
from app.market_data.errors import ExchangeError, FailureCategory
from app.market_data.rate_limit import WeightRateLimiter
from app.news.analysis import RULES_VERSION, analyze
from app.news.fetch import FeedFetcher
from app.news.normalize import (
    InvalidEntry,
    NormalizedItem,
    normalize,
    parse_epoch_ms,
    parse_timestamp,
)
from app.news.parse import (
    FeedFormatError,
    ParsedFeed,
    RawEntry,
    parse_feed,
    parse_okx_announcements,
    parse_okx_status,
)
from app.news.repository import NewsRepository
from app.news.sources import SOURCES, Source

logger = logging.getLogger(__name__)

SERVICE_TYPES = {"0": "WebSocket", "5": "Trading service", "6": "Block trading", "7": "Trading bot",
                 "8": "Trading service (in batches of accounts)", "9": "Trading service (in batches of products)",
                 "10": "Spread trading", "11": "Copy trading", "99": "Others"}
MAINT_TYPES = {"1": "scheduled maintenance", "2": "unscheduled maintenance", "3": "system disruption"}


class NewsCollectionDisabled(RuntimeError):
    """AFA_NEWS_ENABLED is false."""


def _iso_ms(raw: str | None) -> str | None:
    value = parse_epoch_ms(raw)
    return value.isoformat() if value else None


def _status_summary(extra: dict[str, Any]) -> str:
    parts = [f"State: {extra.get('state') or 'unknown'}."]
    if begin := _iso_ms(extra.get("begin")):
        parts.append(f"Begins {begin}.")
    if end := _iso_ms(extra.get("end")):
        parts.append(f"Expected end {end}.")
    if service := SERVICE_TYPES.get(extra.get("serviceType") or ""):
        parts.append(f"Service: {service}.")
    if maint := MAINT_TYPES.get(extra.get("maintType") or ""):
        parts.append(f"Type: {maint}.")
    if extra.get("scheDesc"):
        parts.append(str(extra["scheDesc"]))
    return " ".join(parts)


class NewsCollector:
    def __init__(self, settings: Any, repo: NewsRepository, *, fetcher: FeedFetcher | None = None,
                 okx: Any = None, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
                 sleep: Callable[[float], None] = time.sleep, pacing_clock: Callable[[], float] = time.monotonic) -> None:
        self._s = settings
        self._repo = repo
        self._fetcher = fetcher
        self._okx = okx
        self._clock = clock
        self._ann_pacer = WeightRateLimiter(1, clock=pacing_clock, sleep=sleep, window_seconds=2.0)

    # ------------------------------------------------------------------ run

    def collect(self, source_ids: list[str] | None = None) -> dict[str, Any]:
        if not self._s.news_enabled:
            raise NewsCollectionDisabled("news collection is disabled (AFA_NEWS_ENABLED=false)")
        configured = list(self._s.news_sources)
        chosen = configured if not source_ids else list(dict.fromkeys(source_ids))
        unknown = [s for s in chosen if s not in SOURCES]
        if unknown:
            raise ValueError(f"unknown sources {unknown}; known: {sorted(SOURCES)}")
        not_enabled = [s for s in chosen if s not in configured]
        if not_enabled:
            raise ValueError(f"sources not enabled in AFA_NEWS_SOURCES: {not_enabled}")
        started = self._clock()
        limits = RunLimits(self._s.news_request_budget_per_run, max_failures=10**9)
        reports: list[dict[str, Any]] = []

        def run(_token: CancelToken) -> None:
            for source_id in chosen:
                reports.append(self._collect_one(SOURCES[source_id], limits))

        stopped = None
        try:
            run_with_timeout(self._s.news_job_timeout_seconds, run)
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
        min_poll = max(source.min_poll_seconds, self._s.news_min_poll_seconds)
        last = state.get("last_attempt_at")
        if last is not None and (now - last).total_seconds() < min_poll:
            return {**report, "status": "skipped_poll_interval", "next_allowed_at": last + timedelta(seconds=min_poll)}
        requests_before = limits.requests
        try:
            parsed, http_status, validators = self._fetch(source, state, limits)
        except BudgetExhausted:
            return {**report, "status": "not_attempted", "reason": limits.stopped}
        except OperationCancelled:
            raise
        except (ExchangeError, FeedFormatError) as exc:
            return self._failed(source, state, report, exc, now, limits.requests - requests_before)
        report["requests"] = limits.requests - requests_before
        report["http_status"] = http_status
        if parsed is None:  # 304: unchanged since the stored validators
            self._repo.save_state(source.id, last_attempt_at=now, last_success_at=now, last_status="not_modified",
                                  last_http_status=304, last_error=None, consecutive_failures=0, backoff_until=None,
                                  **validators)
            return {**report, "status": "not_modified"}
        items, invalid = self._normalize(source, parsed)
        seen_at = self._clock()
        result = self._repo.ingest(source, items, seen_at=seen_at,
                                   story_window=timedelta(hours=self._s.news_story_window_hours))
        analyzed, failed = self._analyze(source, result.new_revisions, seen_at)
        self._repo.save_state(source.id, last_attempt_at=now, last_success_at=now, last_status="ok",
                              last_http_status=http_status, last_error=None, consecutive_failures=0, backoff_until=None,
                              last_items_seen=len(parsed.entries), **validators)
        return {**report, "status": "ok", "entries": len(parsed.entries), "invalid": dict(invalid),
                "invalid_total": sum(invalid.values()), "inserted": result.inserted, "revised": result.revised,
                "unchanged": result.unchanged, "duplicates_in_response": result.duplicates_in_response,
                "analyzed": analyzed, "analysis_failed": failed}

    def _failed(self, source: Source, state: dict[str, Any], report: dict[str, Any], exc: Exception, now: datetime,
                requests: int) -> dict[str, Any]:
        if isinstance(exc, ExchangeError):
            category, http_status, detail = exc.category.value, exc.http_status, exc.detail
        else:
            category, http_status, detail = FailureCategory.MALFORMED_RESPONSE.value, None, str(exc)
        failures = int(state.get("consecutive_failures") or 0) + 1
        retry_after = getattr(exc, "retry_after", None)
        backoff_until = None
        if failures >= self._s.news_max_consecutive_failures:
            backoff_until = now + timedelta(seconds=self._s.news_failure_backoff_seconds)
        if retry_after is not None:
            wait = now + timedelta(seconds=min(retry_after, 86400))
            backoff_until = max(backoff_until or wait, wait)
        message = f"{category}: {detail}" if detail else category
        self._repo.save_state(source.id, last_attempt_at=now, last_status="failed", last_http_status=http_status,
                              last_error=message[:200], consecutive_failures=failures, backoff_until=backoff_until)
        logger.warning("News source %s failed (%s); consecutive failures %d", source.id, message, failures)
        return {**report, "status": "failed", "requests": requests,
                "error": {"category": category, "http_status": http_status, "detail": detail or None,
                          "retry_after": retry_after},
                "consecutive_failures": failures, "backoff_until": backoff_until}

    def _fetch(self, source: Source, state: dict[str, Any],
               limits: RunLimits) -> tuple[ParsedFeed | None, int, dict[str, Any]]:
        if source.kind == "rss":
            if self._fetcher is None:
                raise RuntimeError("no feed fetcher configured")
            limits.spend()
            res = self._fetcher.get(source.url, etag=state.get("etag"), last_modified=state.get("last_modified"))
            validators = {"etag": res.etag or state.get("etag"), "last_modified": res.last_modified or state.get("last_modified")}
            if res.not_modified:
                return None, 304, validators
            validators = {"etag": res.etag, "last_modified": res.last_modified}
            return parse_feed(res.body or b""), res.status, validators
        if self._okx is None:
            raise RuntimeError("no OKX adapter configured")
        if source.kind == "okx_status":
            limits.spend()
            return parse_okx_status(self._okx.fetch_system_status()), 200, {}
        entries: list[RawEntry] = []
        invalid = 0
        for page in range(1, self._s.news_okx_announcement_max_pages + 1):
            self._ann_pacer.acquire(1)
            limits.spend()
            parsed = parse_okx_announcements(self._okx.fetch_announcements(page=page))
            entries.extend(parsed.entries)
            invalid += parsed.invalid
            known = self._repo.known_ids(source.id, [e.link for e in parsed.entries if e.link])
            if known or not parsed.entries or (parsed.total_pages is not None and page >= parsed.total_pages):
                break
        return ParsedFeed(entries, invalid), 200, {}

    def _normalize(self, source: Source, parsed: ParsedFeed) -> tuple[list[NormalizedItem], Counter]:
        invalid: Counter = Counter()
        if parsed.invalid:
            invalid["unreadable_row"] += parsed.invalid
        items: list[NormalizedItem] = []
        for entry in parsed.entries:
            if len(items) >= self._s.news_max_items_per_source:
                invalid["over_item_limit"] += 1
                continue
            try:
                items.append(self._normalize_entry(source, entry))
            except InvalidEntry as exc:
                invalid[str(exc)] += 1
        return items, invalid

    def _normalize_entry(self, source: Source, entry: RawEntry) -> NormalizedItem:
        max_chars = self._s.news_summary_max_chars
        if source.kind == "okx_announcements":
            published = parse_epoch_ms(entry.published)
            tags = {"ann_type": entry.extra.get("ann_type"),
                    "business_time": _iso_ms(entry.extra.get("business_p_time"))}
            return normalize(source.id, source.identity, title=entry.title, link=entry.link, guid=None, summary=None,
                             published=published, updated=None, tags=tags, summary_max_chars=max_chars)
        if source.kind == "okx_status":
            extra = dict(entry.extra)
            # tags are fixed at first sight: only fields that do not change. The state and the end time change
            # (OKX: the expected end becomes the actual end) - they live in the summary, i.e. in the revisions.
            tags = {k: extra.get(k) for k in ("serviceType", "maintType", "system", "env")}
            tags["begin"] = _iso_ms(extra.get("begin"))  # identity: system|type|begin
            # an event has no publication time: it is effective from when it was first seen (timestamp "missing")
            return normalize(source.id, source.identity, title=entry.title, link=entry.link or source.url, guid=None,
                             summary=_status_summary(extra), published=None, updated=None, tags=tags,
                             summary_max_chars=max_chars)
        published = parse_timestamp(entry.published) or parse_timestamp(entry.updated)
        return normalize(source.id, source.identity, title=entry.title, link=entry.link, guid=entry.guid,
                         summary=entry.summary, published=published, updated=parse_timestamp(entry.updated),
                         tags={"categories": list(entry.categories)}, summary_max_chars=max_chars)

    def _analyze(self, source: Source, revisions: list[tuple[int, NormalizedItem]], at: datetime) -> tuple[int, int]:
        analyzed = failed = 0
        for revision_id, item in revisions:
            try:
                result = analyze(source, title=item.title, summary=item.summary, tags=item.source_tags)
            except Exception as exc:  # noqa: BLE001 - one bad item must not stop the source; recorded per revision
                self._repo.mark_analysis_failed(revision_id, f"{type(exc).__name__}")
                failed += 1
                continue
            self._repo.save_analysis(revision_id, result, at)  # a database error stops the run
            analyzed += 1
        return analyzed, failed


def reanalyze(repo: NewsRepository, *, since: datetime | None, at: datetime) -> dict[str, int]:
    """Analyse every stored revision that has no analysis under the current rules version (database only)."""
    counts = Counter()
    for revision_id, source_id, title, summary, tags in repo.revisions_to_analyze(RULES_VERSION, since=since):
        source = SOURCES.get(source_id)
        if source is None:
            counts["unknown_source"] += 1
            continue
        try:
            result = analyze(source, title=title, summary=summary, tags=tags or {})
        except Exception as exc:  # noqa: BLE001 - recorded per revision
            repo.mark_analysis_failed(revision_id, type(exc).__name__)
            counts["failed"] += 1
            continue
        counts["analyzed" if repo.save_analysis(revision_id, result, at) else "already_analyzed"] += 1
    return {"rules_version": RULES_VERSION, "analyzed": counts["analyzed"], "already_analyzed": counts["already_analyzed"],
            "failed": counts["failed"], "unknown_source": counts["unknown_source"]}
