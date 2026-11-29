"""News persistence (Stage 8): items, revisions, stories, analyses, symbols and per-source state.

Writes
* ``ingest``: an unknown (source, source_item_id) is inserted with revision 1; a known one whose title or
  summary changed gets a NEW revision (the old text stays); an unchanged one only updates ``last_seen_at``.
  The source's publication time and the item's story are fixed at first sight.
* Stories: a new item joins an existing story only if the normalised title is identical, the story started
  within ``story_window`` of the item's effective time AND either another publisher reported it or the same
  publisher used the same canonical URL (e.g. one Fed release listed in both Fed feeds). Otherwise it starts its
  own story - an identical generic title alone, or a shared URL with a different title, never merges stories.
* ``save_analysis``: one analysis per (revision, rules version); a repeat is a no-op.

Reads (``snapshot``) are point-in-time: an item counts only if first seen at or before ``as_of``; of its
revisions only those seen by then; of their analyses only those computed by then (the newest wins); story
corroboration only from items first seen by then. Later collection or re-analysis never changes the answer
for an earlier ``as_of``.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import (
    NewsAnalysis,
    NewsItem,
    NewsItemRevision,
    NewsItemSymbol,
    NewsSourceState,
    NewsStory,
)
from app.news.analysis import AnalysisResult
from app.news.normalize import NormalizedItem, effective_time
from app.news.sources import Source

_CHUNK = 500
STATE_FIELDS = ("last_attempt_at", "last_success_at", "last_status", "last_http_status", "last_error",
                "consecutive_failures", "backoff_until", "etag", "last_modified", "last_items_seen")


class QueryTooLarge(ValueError):
    """More rows than ``news_max_query_items`` fall into the requested window."""


@dataclass
class IngestResult:
    inserted: int = 0
    revised: int = 0
    unchanged: int = 0
    duplicates_in_response: int = 0
    new_revisions: list[tuple[int, NormalizedItem]] = field(default_factory=list)


@dataclass
class ItemSnapshot:
    """One item as known at ``as_of`` (see ``NewsRepository.snapshot``)."""

    item: NewsItem
    revision: NewsItemRevision
    revisions_known: int
    analysis: NewsAnalysis | None
    symbols: list[NewsItemSymbol]
    story_publishers: frozenset[str]  # publishers of the story's items known at as_of (incl. this one)


def _chunks(values: Sequence[Any]) -> Iterable[Sequence[Any]]:
    for i in range(0, len(values), _CHUNK):
        yield values[i:i + _CHUNK]


class NewsRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    # ------------------------------------------------------------------ source state

    def states(self) -> dict[str, dict[str, Any]]:
        with self._sessions() as session:
            return {row.source: {k: getattr(row, k) for k in STATE_FIELDS}
                    for row in session.scalars(select(NewsSourceState))}

    def state(self, source_id: str) -> dict[str, Any]:
        return self.states().get(source_id, {})

    def save_state(self, source_id: str, **values: Any) -> None:
        unknown = set(values) - set(STATE_FIELDS)
        if unknown:
            raise ValueError(f"unknown state fields {sorted(unknown)}")
        with self._sessions() as session, session.begin():
            row = session.get(NewsSourceState, source_id)
            if row is None:
                row = NewsSourceState(source=source_id, consecutive_failures=0)
                session.add(row)
            for key, value in values.items():
                setattr(row, key, value)

    # ------------------------------------------------------------------ ingest

    def known_ids(self, source_id: str, ids: Sequence[str]) -> set[str]:
        out: set[str] = set()
        with self._sessions() as session:
            for chunk in _chunks(list(ids)):
                out.update(session.scalars(select(NewsItem.source_item_id).where(
                    NewsItem.source == source_id, NewsItem.source_item_id.in_(chunk))))
        return out

    def _story_for(self, session: Session, item: NormalizedItem, publisher: str, effective: datetime,
                   window: timedelta, now: datetime) -> int:
        candidates = session.scalars(select(NewsStory).where(
            NewsStory.title_fingerprint == item.title_fingerprint,
            NewsStory.first_effective_at >= effective - window,
            NewsStory.first_effective_at <= effective + window).order_by(NewsStory.first_effective_at, NewsStory.id))
        for story in candidates:
            members = session.execute(select(NewsItem.publisher, NewsItem.url_hash).where(
                NewsItem.story_id == story.id)).all()
            if any(p != publisher or u == item.url_hash for p, u in members):
                return story.id
        story = NewsStory(title_fingerprint=item.title_fingerprint, first_effective_at=effective, created_at=now)
        session.add(story)
        session.flush()
        return story.id

    def ingest(self, source: Source, items: Sequence[NormalizedItem], *, seen_at: datetime,
               story_window: timedelta) -> IngestResult:
        result = IngestResult()
        batch: dict[str, NormalizedItem] = {}
        for item in items:
            if item.source_item_id in batch:
                result.duplicates_in_response += 1
                continue
            batch[item.source_item_id] = item
        with self._sessions() as session, session.begin():
            for item in batch.values():
                row = session.scalar(select(NewsItem).where(NewsItem.source == source.id,
                                                            NewsItem.source_item_id == item.source_item_id))
                if row is None:
                    effective, quality = effective_time(item.published_at, seen_at)
                    story_id = self._story_for(session, item, source.publisher, effective, story_window, seen_at)
                    row = NewsItem(source=source.id, publisher=source.publisher, source_item_id=item.source_item_id,
                                   url=item.url, canonical_url=item.canonical_url, url_hash=item.url_hash,
                                   title_fingerprint=item.title_fingerprint, story_id=story_id,
                                   published_at=item.published_at, effective_at=effective, timestamp_quality=quality,
                                   first_seen_at=seen_at, last_seen_at=seen_at, current_revision=1,
                                   source_tags=item.source_tags)
                    session.add(row)
                    session.flush()
                    revision = 1
                    result.inserted += 1
                else:
                    current = session.scalar(select(NewsItemRevision).where(
                        NewsItemRevision.item_id == row.id, NewsItemRevision.revision == row.current_revision))
                    row.last_seen_at = max(row.last_seen_at, seen_at)
                    if current is not None and current.content_hash == item.content_hash:
                        result.unchanged += 1
                        continue
                    revision = row.current_revision + 1
                    row.current_revision = revision
                    result.revised += 1
                rev = NewsItemRevision(item_id=row.id, revision=revision, title=item.title, summary=item.summary,
                                       content_hash=item.content_hash, seen_at=seen_at,
                                       source_updated_at=item.source_updated_at, analysis_status="pending")
                session.add(rev)
                session.flush()
                result.new_revisions.append((rev.id, item))
        return result

    # ------------------------------------------------------------------ analysis

    def save_analysis(self, revision_id: int, result: AnalysisResult, analyzed_at: datetime) -> bool:
        """Store one analysis (False if this revision already has one under this rules version)."""
        with self._sessions() as session, session.begin():
            exists = session.scalar(select(NewsAnalysis.id).where(NewsAnalysis.revision_id == revision_id,
                                                                  NewsAnalysis.rules_version == result.rules_version))
            if exists is not None:
                return False
            analysis = NewsAnalysis(
                revision_id=revision_id, rules_version=result.rules_version, analyzed_at=analyzed_at,
                category=result.category, category_basis=result.category_basis, rule_strength=result.rule_strength,
                credibility=result.credibility, base_impact=result.base_impact, confidence=result.confidence,
                relevance=result.relevance, market_wide=result.market_wide, market_relevance=result.market_relevance,
                evidence=result.evidence, explanation=result.explanation)
            session.add(analysis)
            session.flush()
            for s in result.symbols:
                session.add(NewsItemSymbol(
                    analysis_id=analysis.id, currency=s.currency[:20], match_type=s.match_type, location=s.location,
                    matched_text=s.matched_text[:64], relevance=s.relevance, confidence=s.confidence,
                    direction=s.direction, direction_basis=(s.direction_basis or None) and s.direction_basis[:300],
                    direction_confidence=s.direction_confidence))
            rev = session.get(NewsItemRevision, revision_id)
            if rev is not None:
                rev.analysis_status, rev.analysis_error = "done", None
            return True

    def mark_analysis_failed(self, revision_id: int, error: str) -> None:
        with self._sessions() as session, session.begin():
            rev = session.get(NewsItemRevision, revision_id)
            if rev is not None:
                rev.analysis_status, rev.analysis_error = "failed", error[:200]

    def revisions_to_analyze(self, rules_version: str, *, since: datetime | None = None,
                             limit: int = 10_000) -> list[tuple[int, str, str, str, dict[str, Any]]]:
        """(revision id, source id, title, summary, tags) of revisions without an analysis under this version."""
        done = select(NewsAnalysis.revision_id).where(NewsAnalysis.rules_version == rules_version)
        query = (select(NewsItemRevision.id, NewsItem.source, NewsItemRevision.title, NewsItemRevision.summary,
                        NewsItem.source_tags)
                 .join(NewsItem, NewsItem.id == NewsItemRevision.item_id)
                 .where(NewsItemRevision.id.not_in(done)).order_by(NewsItemRevision.id).limit(limit))
        if since is not None:
            query = query.where(NewsItemRevision.seen_at >= since)
        with self._sessions() as session:
            return [tuple(row) for row in session.execute(query).all()]

    # ------------------------------------------------------------------ point-in-time reads

    def snapshot(self, *, as_of: datetime, start: datetime | None = None, sources: Sequence[str] | None = None,
                 item_ids: Sequence[int] | None = None, max_items: int = 20_000) -> list[ItemSnapshot]:
        """Items known at ``as_of`` (first seen by then) whose effective time is >= ``start``, newest first."""
        query = select(NewsItem).where(NewsItem.first_seen_at <= as_of)
        if start is not None:
            query = query.where(NewsItem.effective_at >= start)
        if sources:
            query = query.where(NewsItem.source.in_(list(sources)))
        if item_ids is not None:
            query = query.where(NewsItem.id.in_(list(item_ids)))
        query = query.order_by(NewsItem.effective_at.desc(), NewsItem.id.desc()).limit(max_items + 1)
        with self._sessions() as session:
            items = list(session.scalars(query))
            if len(items) > max_items:
                raise QueryTooLarge(f"more than {max_items} items in the window: narrow it")
            if not items:
                return []
            revisions: dict[int, list[NewsItemRevision]] = defaultdict(list)
            for chunk in _chunks([i.id for i in items]):
                for rev in session.scalars(select(NewsItemRevision).where(
                        NewsItemRevision.item_id.in_(chunk), NewsItemRevision.seen_at <= as_of)):
                    revisions[rev.item_id].append(rev)
            visible = {item_id: max(revs, key=lambda r: r.revision) for item_id, revs in revisions.items()}
            analyses: dict[int, NewsAnalysis] = {}
            for chunk in _chunks([r.id for r in visible.values()]):
                for a in session.scalars(select(NewsAnalysis).where(
                        NewsAnalysis.revision_id.in_(chunk), NewsAnalysis.analyzed_at <= as_of)):
                    best = analyses.get(a.revision_id)
                    if best is None or (a.analyzed_at, a.id) > (best.analyzed_at, best.id):
                        analyses[a.revision_id] = a
            symbols: dict[int, list[NewsItemSymbol]] = defaultdict(list)
            for chunk in _chunks([a.id for a in analyses.values()]):
                for s in session.scalars(select(NewsItemSymbol).where(NewsItemSymbol.analysis_id.in_(chunk))
                                         .order_by(NewsItemSymbol.id)):
                    symbols[s.analysis_id].append(s)
            publishers: dict[int, set[str]] = defaultdict(set)
            for chunk in _chunks(sorted({i.story_id for i in items})):
                for story_id, publisher in session.execute(select(NewsItem.story_id, NewsItem.publisher).where(
                        NewsItem.story_id.in_(chunk), NewsItem.first_seen_at <= as_of)):
                    publishers[story_id].add(publisher)
        out = []
        for item in items:
            rev = visible.get(item.id)
            if rev is None:  # cannot happen for consistent data (revision 1 is seen with the item); skip safely
                continue
            analysis = analyses.get(rev.id)
            out.append(ItemSnapshot(item, rev, len(revisions[item.id]), analysis,
                                    symbols.get(analysis.id, []) if analysis else [],
                                    frozenset(publishers.get(item.story_id, {item.publisher}))))
        return out

    def revisions_known(self, item_id: int, as_of: datetime) -> list[NewsItemRevision]:
        with self._sessions() as session:
            return list(session.scalars(select(NewsItemRevision).where(
                NewsItemRevision.item_id == item_id, NewsItemRevision.seen_at <= as_of)
                .order_by(NewsItemRevision.revision)))

    def story_members(self, story_id: int, as_of: datetime) -> list[NewsItem]:
        with self._sessions() as session:
            return list(session.scalars(select(NewsItem).where(
                NewsItem.story_id == story_id, NewsItem.first_seen_at <= as_of).order_by(NewsItem.id)))

    def counts(self) -> dict[str, int]:
        with self._sessions() as session:
            return {model.__tablename__: session.scalar(select(func.count()).select_from(model)) or 0
                    for model in (NewsItem, NewsItemRevision, NewsAnalysis, NewsStory)}
