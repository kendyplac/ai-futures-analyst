"""Macro calendar persistence (Stage 9): events, their revisions, analyses and per-source state.

Writes
* ``ingest_calendar``: an unknown ``event_key`` is inserted with revision 1; a known one whose calendar fields
  changed (title, description, location, scheduled time, listed, status) gets a NEW revision that carries the
  values already attached; an unchanged one only updates ``last_seen_at``. The event's canonical name, country,
  time zone, local date and ``source_meta`` are fixed at first sight.
* Unlisting: a future event (scheduled after ``seen_at``) that a successful calendar response no longer lists gets
  a revision with ``listed=False`` - unless that response lists fewer than ``unlist_min_fraction`` of the future
  events currently listed (a truncated or broken response must not unlist the calendar). A key that reappears is
  listed again by its next revision.
* ``attach_rate_changes``: each target range change is attached to the "FOMC Meeting" event of the day before its
  effective date (the decision day; see ``app.macro.parse``) as actual = new level, previous = the level before,
  ``change_bp`` and unit. A new revision is written only when the values differ; calendar fields are carried over.
  Changes without such an event (unscheduled actions, dates outside the calendar) are counted, never forced.
* ``save_analyses``: one analysis per (event, rules version); a repeat is a no-op.

Reads (``snapshot``) are point-in-time: an event counts only if first seen at or before ``as_of``; of its
revisions only those seen by then (the newest is "current"); of its analyses only those computed by then (the
newest wins). The time window applies to the scheduled time known at ``as_of``. Later collection never changes the
answer for an earlier ``as_of``.
"""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, and_, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import (
    MacroEvent,
    MacroEventAnalysis,
    MacroEventRevision,
    MacroSourceState,
)
from app.macro.analysis import Classification
from app.macro.normalize import NormalizedEvent
from app.macro.parse import RateChange
from app.macro.sources import Source

_CHUNK = 500
STATE_FIELDS = ("last_attempt_at", "last_success_at", "last_status", "last_http_status", "last_error",
                "consecutive_failures", "backoff_until", "etag", "last_modified", "last_items_seen")
CALENDAR_FIELDS = ("title", "description", "location", "scheduled_at", "scheduled_local", "time_known", "listed",
                   "source_status")
VALUE_FIELDS = ("forecast", "previous", "actual", "unit", "change_bp", "values_source")
DECISION_EVENT = "FOMC Meeting"


class QueryTooLarge(ValueError):
    """More events than ``macro_max_query_items`` fall into the requested window."""


@dataclass
class IngestResult:
    inserted: int = 0
    revised: int = 0
    unchanged: int = 0
    unlisted: int = 0
    unlisting_skipped: str | None = None
    duplicates_in_response: int = 0
    new_events: list[tuple[int, NormalizedEvent]] = field(default_factory=list)


@dataclass
class ValuesResult:
    attached: int = 0
    unchanged: int = 0
    unmatched: list[str] = field(default_factory=list)  # effective dates with no decision event in the calendar


@dataclass
class EventSnapshot:
    """One event as known at ``as_of`` (see ``MacroRepository.snapshot``)."""

    event: MacroEvent
    revision: MacroEventRevision  # the newest revision seen by as_of
    revisions: list[MacroEventRevision]  # every revision seen by as_of, oldest first
    analysis: MacroEventAnalysis | None


def _chunks(values: Sequence[Any]) -> Iterable[Sequence[Any]]:
    for i in range(0, len(values), _CHUNK):
        yield values[i:i + _CHUNK]


def _jsonable(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def content_hash(fields: dict[str, Any]) -> str:
    payload = {k: _jsonable(fields.get(k)) for k in (*CALENDAR_FIELDS, *VALUE_FIELDS)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _fields(rev: MacroEventRevision) -> dict[str, Any]:
    return {k: getattr(rev, k) for k in (*CALENDAR_FIELDS, *VALUE_FIELDS)}


def decision_day(change: RateChange) -> date:
    """The FOMC decision day of a target change: the day before its effective (listed) date."""
    return change.effective_date - timedelta(days=1)


def _unit(level: str) -> str:
    return "percent (federal funds target range)" if "-" in level else "percent (federal funds target rate)"


class MacroRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    # ------------------------------------------------------------------ source state

    def states(self) -> dict[str, dict[str, Any]]:
        with self._sessions() as session:
            return {row.source: {k: getattr(row, k) for k in STATE_FIELDS}
                    for row in session.scalars(select(MacroSourceState))}

    def state(self, source_id: str) -> dict[str, Any]:
        return self.states().get(source_id, {})

    def save_state(self, source_id: str, **values: Any) -> None:
        unknown = set(values) - set(STATE_FIELDS)
        if unknown:
            raise ValueError(f"unknown state fields {sorted(unknown)}")
        with self._sessions() as session, session.begin():
            row = session.get(MacroSourceState, source_id)
            if row is None:
                row = MacroSourceState(source=source_id, consecutive_failures=0)
                session.add(row)
            for key, value in values.items():
                setattr(row, key, value)

    # ------------------------------------------------------------------ writes

    @staticmethod
    def _current(session: Session, where: Any) -> dict[int, MacroEventRevision]:
        query = (select(MacroEventRevision)
                 .join(MacroEvent, and_(MacroEvent.id == MacroEventRevision.event_id,
                                        MacroEvent.current_revision == MacroEventRevision.revision))
                 .where(where))
        return {rev.event_id: rev for rev in session.scalars(query)}

    @staticmethod
    def _add_revision(session: Session, event: MacroEvent, fields: dict[str, Any], seen_at: datetime,
                      changed_by: str, *, first: bool = False) -> None:
        if not first:  # a new event is inserted with current_revision=1 already
            event.current_revision += 1
        session.add(MacroEventRevision(event_id=event.id, revision=event.current_revision, seen_at=seen_at,
                                       changed_by=changed_by, content_hash=content_hash(fields), **fields))

    def ingest_calendar(self, source: Source, events: Sequence[NormalizedEvent], *, seen_at: datetime,
                        unlist_min_fraction: float) -> IngestResult:
        result = IngestResult()
        batch: dict[str, NormalizedEvent] = {}
        for ev in events:
            if ev.event_key in batch:
                result.duplicates_in_response += 1
                continue
            batch[ev.event_key] = ev
        with self._sessions() as session, session.begin():
            existing = {e.event_key: e for e in session.scalars(select(MacroEvent).where(MacroEvent.source == source.id))}
            current = self._current(session, MacroEvent.source == source.id)
            fresh: list[tuple[MacroEvent, NormalizedEvent]] = []
            for key, ev in batch.items():
                calendar = {"title": ev.title, "description": ev.description, "location": ev.location,
                            "scheduled_at": ev.scheduled_at, "scheduled_local": ev.scheduled_local,
                            "time_known": ev.time_known, "listed": True, "source_status": ev.source_status}
                row = existing.get(key)
                if row is None:
                    row = MacroEvent(event_key=key, name=ev.name, country=ev.country, source=source.id,
                                     original_timezone=ev.original_timezone, local_date=ev.local_date.isoformat(),
                                     first_seen_at=seen_at, last_seen_at=seen_at, current_revision=1,
                                     source_meta=ev.meta)
                    session.add(row)
                    fresh.append((row, ev))
                    continue
                row.last_seen_at = max(row.last_seen_at, seen_at)
                rev = current.get(row.id)
                fields = {**(_fields(rev) if rev is not None else dict.fromkeys(VALUE_FIELDS)), **calendar}
                if rev is not None and rev.content_hash == content_hash(fields):
                    result.unchanged += 1
                    continue
                self._add_revision(session, row, fields, seen_at, source.id)
                result.revised += 1
            session.flush()  # ids for the new events
            for row, ev in fresh:
                fields = {"title": ev.title, "description": ev.description, "location": ev.location,
                          "scheduled_at": ev.scheduled_at, "scheduled_local": ev.scheduled_local,
                          "time_known": ev.time_known, "listed": True, "source_status": ev.source_status,
                          **dict.fromkeys(VALUE_FIELDS)}
                self._add_revision(session, row, fields, seen_at, source.id, first=True)
                result.new_events.append((row.id, ev))
            result.inserted = len(fresh)
            # unlisting: future events the response no longer lists
            listed_future = [e for e in existing.values()
                             if (r := current.get(e.id)) is not None and r.listed and r.scheduled_at > seen_at]
            missing = [e for e in listed_future if e.event_key not in batch]
            in_response = sum(1 for ev in batch.values() if ev.scheduled_at > seen_at)
            if missing:
                if in_response < unlist_min_fraction * len(listed_future):
                    result.unlisting_skipped = (f"response lists {in_response} future events, fewer than "
                                                f"{unlist_min_fraction:.0%} of the {len(listed_future)} listed")
                else:
                    for row in missing:
                        self._add_revision(session, row, {**_fields(current[row.id]), "listed": False}, seen_at,
                                           source.id)
                    result.unlisted = len(missing)
        return result

    def attach_rate_changes(self, source: Source, changes: Sequence[RateChange], *, seen_at: datetime) -> ValuesResult:
        result = ValuesResult()
        ordered = sorted(changes, key=lambda c: c.effective_date)
        with self._sessions() as session, session.begin():
            meetings = {e.local_date: e for e in session.scalars(
                select(MacroEvent).where(MacroEvent.name == DECISION_EVENT, MacroEvent.event_key.like("%|1"))
                .order_by(MacroEvent.id))}
            current = self._current(session, MacroEvent.name == DECISION_EVENT)
            previous: str | None = None
            for change in ordered:
                row = meetings.get(decision_day(change).isoformat())
                prior, previous = previous, change.level
                if row is None or row.id not in current:
                    result.unmatched.append(change.effective_date.isoformat())
                    continue
                values = {"forecast": None, "previous": prior, "actual": change.level, "unit": _unit(change.level),
                          "change_bp": change.change_bp, "values_source": source.id}
                fields = {**_fields(current[row.id]), **values}
                if current[row.id].content_hash == content_hash(fields):
                    result.unchanged += 1
                    continue
                self._add_revision(session, row, fields, seen_at, source.id)
                result.attached += 1
        return result

    def save_analyses(self, items: Sequence[tuple[int, Classification]], analyzed_at: datetime) -> int:
        """Store analyses; (event, rules version) pairs that already have one are skipped. Returns how many."""
        saved = 0
        with self._sessions() as session, session.begin():
            for chunk in _chunks(list(items)):
                versions = {c.rules_version for _, c in chunk}
                done = set(session.execute(select(MacroEventAnalysis.event_id, MacroEventAnalysis.rules_version).where(
                    MacroEventAnalysis.event_id.in_([i for i, _ in chunk]),
                    MacroEventAnalysis.rules_version.in_(versions))).all())
                for event_id, c in chunk:
                    if (event_id, c.rules_version) in done:
                        continue
                    done.add((event_id, c.rules_version))
                    session.add(MacroEventAnalysis(
                        event_id=event_id, rules_version=c.rules_version, analyzed_at=analyzed_at,
                        canonical_name=c.canonical_name[:255], category=c.category, importance=c.importance,
                        btc_relevance=c.btc_relevance, evidence={**c.evidence, "market_wide": c.market_wide}))
                    saved += 1
        return saved

    def events_to_analyze(self, rules_version: str) -> list[tuple[int, str, dict[str, Any]]]:
        """(event id, canonical name, source_meta) of events without an analysis under this rules version."""
        done = select(MacroEventAnalysis.event_id).where(MacroEventAnalysis.rules_version == rules_version)
        with self._sessions() as session:
            return [tuple(r) for r in session.execute(select(MacroEvent.id, MacroEvent.name, MacroEvent.source_meta)
                                                      .where(MacroEvent.id.not_in(done)).order_by(MacroEvent.id))]

    # ------------------------------------------------------------------ point-in-time reads

    def snapshot(self, *, as_of: datetime, start: datetime | None = None, end: datetime | None = None,
                 event_ids: Sequence[int] | None = None, countries: Sequence[str] | None = None,
                 max_items: int = 20_000) -> list[EventSnapshot]:
        """Events known at ``as_of`` whose scheduled time (as known at ``as_of``) is in [start, end), by time."""
        cand = (select(MacroEventRevision.event_id).join(MacroEvent, MacroEvent.id == MacroEventRevision.event_id)
                .where(MacroEvent.first_seen_at <= as_of, MacroEventRevision.seen_at <= as_of))
        if start is not None:
            cand = cand.where(MacroEventRevision.scheduled_at >= start)
        if end is not None:
            cand = cand.where(MacroEventRevision.scheduled_at < end)
        if event_ids is not None:
            cand = cand.where(MacroEventRevision.event_id.in_(list(event_ids)))
        if countries:
            cand = cand.where(MacroEvent.country.in_(list(countries)))
        with self._sessions() as session:
            ids = list(session.scalars(cand.distinct().order_by(MacroEventRevision.event_id).limit(max_items + 1)))
            if len(ids) > max_items:
                raise QueryTooLarge(f"more than {max_items} events in the window: narrow it")
            if not ids:
                return []
            events: dict[int, MacroEvent] = {}
            revisions: dict[int, list[MacroEventRevision]] = defaultdict(list)
            analyses: dict[int, MacroEventAnalysis] = {}
            for chunk in _chunks(ids):
                events.update({e.id: e for e in session.scalars(select(MacroEvent).where(MacroEvent.id.in_(chunk)))})
                for rev in session.scalars(select(MacroEventRevision).where(
                        MacroEventRevision.event_id.in_(chunk), MacroEventRevision.seen_at <= as_of)
                        .order_by(MacroEventRevision.revision)):
                    revisions[rev.event_id].append(rev)
                for a in session.scalars(select(MacroEventAnalysis).where(
                        MacroEventAnalysis.event_id.in_(chunk), MacroEventAnalysis.analyzed_at <= as_of)):
                    best = analyses.get(a.event_id)
                    if best is None or (a.analyzed_at, a.id) > (best.analyzed_at, best.id):
                        analyses[a.event_id] = a
        out = []
        for event_id in ids:
            revs = revisions.get(event_id)
            if not revs:
                continue
            rev = revs[-1]
            if (start is not None and rev.scheduled_at < start) or (end is not None and rev.scheduled_at >= end):
                continue  # an earlier revision was in the window, the one known at as_of is not
            out.append(EventSnapshot(events[event_id], rev, revs, analyses.get(event_id)))
        out.sort(key=lambda s: (s.revision.scheduled_at, s.event.id))
        return out

    def coverage(self, as_of: datetime) -> dict[str, Any]:
        """What the calendar held at ``as_of``: events known, the first sighting, the latest change seen and the
        latest scheduled time among listed events (by their revision current at ``as_of``)."""
        latest = (select(MacroEventRevision.event_id, func.max(MacroEventRevision.revision).label("rev"))
                  .where(MacroEventRevision.seen_at <= as_of).group_by(MacroEventRevision.event_id).subquery())
        with self._sessions() as session:
            known, first = session.execute(select(func.count(MacroEvent.id), func.min(MacroEvent.first_seen_at))
                                           .where(MacroEvent.first_seen_at <= as_of)).one()
            last_change = session.scalar(select(func.max(MacroEventRevision.seen_at))
                                         .where(MacroEventRevision.seen_at <= as_of))
            horizon = session.scalar(
                select(func.max(MacroEventRevision.scheduled_at))
                .join(latest, and_(latest.c.event_id == MacroEventRevision.event_id,
                                   latest.c.rev == MacroEventRevision.revision))
                .where(MacroEventRevision.listed.is_(True)))
        return {"events_known": known or 0, "first_seen_at": first, "latest_change_seen_at": last_change,
                "horizon_end": horizon}

    def counts(self) -> dict[str, int]:
        with self._sessions() as session:
            return {model.__tablename__: session.scalar(select(func.count()).select_from(model)) or 0
                    for model in (MacroEvent, MacroEventRevision, MacroEventAnalysis)}

    def latest_seen(self) -> datetime | None:
        with self._sessions() as session:
            return session.scalar(select(func.max(MacroEvent.last_seen_at)))
