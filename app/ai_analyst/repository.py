"""AI analyst persistence (Stage 10): model requests (runs), validated news classifications and commentaries.

Writes are atomic: a run and the output it produced are stored in one transaction. A run is stored for every
request that was sent (whatever its outcome) - the daily budgets are summed from these rows.

Reads are point-in-time by KNOWLEDGE time: a classification or commentary exists for an ``as_of`` only if it was
created (the model answered and the output was validated) at or before ``as_of``. A commentary is in addition about
an input time ``input_as_of`` <= its ``created_at``. Later requests never change the answer for an earlier
``as_of``.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, and_, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import (
    AiCommentary,
    AiNewsClassification,
    AiRun,
    NewsAnalysis,
    NewsItem,
    NewsItemRevision,
    NewsItemSymbol,
)

RUN_FIELDS = ("kind", "subject", "provider", "model_requested", "model_served", "prompt_version", "input_hash",
              "input_chars", "started_at", "finished_at", "status", "error_category", "error_message", "request_id",
              "stop_reason", "refusal_category", "fallback_used", "input_tokens", "output_tokens",
              "cache_creation_input_tokens", "cache_read_input_tokens", "estimated_cost_micro_usd", "cost_basis")
BILLED_FAILURES = ("invalid_output", "rejected", "refused", "truncated")


class QueryTooLarge(ValueError):
    """More rows than ``ai_max_query_items`` fall into the requested window."""


class AiRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    # ------------------------------------------------------------------ writes

    def save(self, run: dict[str, Any], *, classification: dict[str, Any] | None = None,
             commentary: dict[str, Any] | None = None) -> tuple[int, int | None]:
        """Store a run and (optionally) the output it produced; returns (run id, output id)."""
        unknown = set(run) - set(RUN_FIELDS)
        if unknown:
            raise ValueError(f"unknown run fields {sorted(unknown)}")
        with self._sessions() as session, session.begin():
            row = AiRun(**run)
            session.add(row)
            session.flush()
            output_id = None
            if classification is not None:
                out = AiNewsClassification(run_id=row.id, **classification)
                session.add(out)
                session.flush()
                output_id = out.id
            elif commentary is not None:
                out = AiCommentary(run_id=row.id, **commentary)
                session.add(out)
                session.flush()
                output_id = out.id
            return row.id, output_id

    # ------------------------------------------------------------------ budget

    def usage_since(self, since: datetime) -> dict[str, int]:
        """Requests, tokens (all kinds) and estimated cost (micro-USD) of the runs started at or after ``since``."""
        tokens = (func.coalesce(AiRun.input_tokens, 0) + func.coalesce(AiRun.output_tokens, 0)
                  + func.coalesce(AiRun.cache_creation_input_tokens, 0) + func.coalesce(AiRun.cache_read_input_tokens, 0))
        with self._sessions() as session:
            requests, total, cost = session.execute(
                select(func.count(AiRun.id), func.coalesce(func.sum(tokens), 0),
                       func.coalesce(func.sum(AiRun.estimated_cost_micro_usd), 0))
                .where(AiRun.started_at >= since)).one()
        return {"requests": int(requests or 0), "tokens": int(total or 0), "cost_micro_usd": int(cost or 0)}

    # ------------------------------------------------------------------ news selection

    def news_revisions_to_classify(self, *, since: datetime, prompt_version: str, model: str,
                                   limit: int) -> list[tuple[NewsItemRevision, NewsItem]]:
        """The current revision of each news item, newest first, if it was seen at or after ``since``, has no stored
        classification under (prompt version, model) and no earlier BILLED failure for the same (revision, prompt
        version, model) - a paid failure is not repeated automatically (an ``api_error`` is not billed and is
        retried)."""
        done = select(AiNewsClassification.revision_id).where(AiNewsClassification.prompt_version == prompt_version,
                                                              AiNewsClassification.model == model)
        failed = select(AiRun.subject).where(AiRun.kind == "news_classification", AiRun.prompt_version == prompt_version,
                                             AiRun.model_requested == model, AiRun.status.in_(BILLED_FAILURES))
        query = (select(NewsItemRevision, NewsItem)
                 .join(NewsItem, and_(NewsItem.id == NewsItemRevision.item_id,
                                      NewsItem.current_revision == NewsItemRevision.revision))
                 .where(NewsItemRevision.seen_at >= since, NewsItemRevision.id.not_in(done))
                 .order_by(NewsItemRevision.seen_at.desc(), NewsItemRevision.id.desc()))
        out: list[tuple[NewsItemRevision, NewsItem]] = []
        with self._sessions() as session:
            failed_subjects = set(session.scalars(failed))
            for rev, item in session.execute(query):
                if f"news_revision:{rev.id}" in failed_subjects:
                    continue
                out.append((rev, item))
                if len(out) >= limit:
                    break
        return out

    # ------------------------------------------------------------------ point-in-time reads

    def classifications(self, *, as_of: datetime, start: datetime | None = None, item_ids: Sequence[int] | None = None,
                        max_items: int = 20_000) -> list[AiNewsClassification]:
        """Classifications created in [start, as_of], newest first."""
        query = select(AiNewsClassification).where(AiNewsClassification.created_at <= as_of)
        if start is not None:
            query = query.where(AiNewsClassification.created_at >= start)
        if item_ids is not None:
            query = query.where(AiNewsClassification.item_id.in_(list(item_ids)))
        query = query.order_by(AiNewsClassification.created_at.desc(), AiNewsClassification.id.desc()).limit(max_items + 1)
        with self._sessions() as session:
            rows = list(session.scalars(query))
        if len(rows) > max_items:
            raise QueryTooLarge(f"more than {max_items} classifications in the window: narrow it")
        return rows

    def news_context(self, revision_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        """The classified revisions with their items (title, summary, source, url, revision number, seen time)."""
        if not revision_ids:
            return {}
        with self._sessions() as session:
            rows = session.execute(select(NewsItemRevision, NewsItem)
                                   .join(NewsItem, NewsItem.id == NewsItemRevision.item_id)
                                   .where(NewsItemRevision.id.in_(list(revision_ids)))).all()
            return {rev.id: {"item_id": item.id, "source": item.source, "publisher": item.publisher, "url": item.url,
                             "revision": rev.revision, "revision_seen_at": rev.seen_at, "title": rev.title,
                             "summary": rev.summary, "published_at": item.published_at,
                             "first_seen_at": item.first_seen_at} for rev, item in rows}

    def current_revisions(self, item_ids: Sequence[int], as_of: datetime) -> dict[int, int]:
        """The newest revision number of each item seen at or before ``as_of``."""
        if not item_ids:
            return {}
        with self._sessions() as session:
            return dict(session.execute(select(NewsItemRevision.item_id, func.max(NewsItemRevision.revision))
                                        .where(NewsItemRevision.item_id.in_(list(item_ids)),
                                               NewsItemRevision.seen_at <= as_of)
                                        .group_by(NewsItemRevision.item_id)).all())

    def rule_analyses(self, revision_ids: Sequence[int], as_of: datetime) -> dict[int, dict[str, Any]]:
        """The Stage 8 rule analysis of each revision known at ``as_of`` (newest analysis wins): category and the
        currencies it found - for the side-by-side comparison with the model's classification."""
        out: dict[int, dict[str, Any]] = {}
        if not revision_ids:
            return out
        with self._sessions() as session:
            best: dict[int, NewsAnalysis] = {}
            for a in session.scalars(select(NewsAnalysis).where(NewsAnalysis.revision_id.in_(list(revision_ids)),
                                                                NewsAnalysis.analyzed_at <= as_of)):
                cur = best.get(a.revision_id)
                if cur is None or (a.analyzed_at, a.id) > (cur.analyzed_at, cur.id):
                    best[a.revision_id] = a
            symbols: dict[int, list[str]] = {}
            if best:
                for analysis_id, currency in session.execute(
                        select(NewsItemSymbol.analysis_id, NewsItemSymbol.currency)
                        .where(NewsItemSymbol.analysis_id.in_([a.id for a in best.values()]))
                        .order_by(NewsItemSymbol.id)):
                    symbols.setdefault(analysis_id, []).append(currency)
            for revision_id, a in best.items():
                out[revision_id] = {"rules_version": a.rules_version, "analyzed_at": a.analyzed_at,
                                    "category": a.category, "market_wide": a.market_wide,
                                    "currencies": sorted(set(symbols.get(a.id, [])))}
        return out

    def commentaries(self, *, exchange: str, symbol: str, as_of: datetime, limit: int = 20) -> list[AiCommentary]:
        """Commentaries on one instrument known at ``as_of`` (created by then), newest first."""
        with self._sessions() as session:
            return list(session.scalars(
                select(AiCommentary).where(AiCommentary.exchange == exchange, AiCommentary.symbol == symbol,
                                           AiCommentary.created_at <= as_of, AiCommentary.input_as_of <= as_of)
                .order_by(AiCommentary.created_at.desc(), AiCommentary.id.desc()).limit(limit)))

    def runs(self, *, as_of: datetime, start: datetime, kinds: Sequence[str] = (), statuses: Sequence[str] = (),
             limit: int = 100, offset: int = 0) -> tuple[list[AiRun], int]:
        """Runs started in [start, as_of], newest first, with the total count."""
        where = [AiRun.started_at >= start, AiRun.started_at <= as_of]
        if kinds:
            where.append(AiRun.kind.in_(list(kinds)))
        if statuses:
            where.append(AiRun.status.in_(list(statuses)))
        with self._sessions() as session:
            total = session.scalar(select(func.count(AiRun.id)).where(*where)) or 0
            rows = list(session.scalars(select(AiRun).where(*where).order_by(AiRun.started_at.desc(), AiRun.id.desc())
                                        .offset(offset).limit(limit)))
        return rows, int(total)

    def run(self, run_id: int) -> AiRun | None:
        with self._sessions() as session:
            return session.get(AiRun, run_id)

    def counts(self) -> dict[str, int]:
        with self._sessions() as session:
            return {model.__tablename__: session.scalar(select(func.count()).select_from(model)) or 0
                    for model in (AiRun, AiNewsClassification, AiCommentary)}
