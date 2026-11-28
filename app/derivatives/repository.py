"""Derivatives persistence: idempotent batch upserts and point-in-time reads. No network access.

Write rules (``save``):
* records are validated domain objects (app.derivatives.models); rows are built from them only;
* duplicates inside a batch collapse to the most recently received one;
* a FINAL stored row is immutable: a different value for the same key is counted as a conflict
  and not written (the first final value wins, nothing is silently overwritten);
* a PROVISIONAL stored row is replaced by a newer (later received) version or by the final one;
* inserts use ON CONFLICT DO NOTHING, so concurrent writers cannot create duplicates.

Read rules (``query`` / ``latest``): ``as_of`` is mandatory. Only rows whose ``available_at``
(default) - or ``received_at`` with ``knowledge=Knowledge.RECEIVED`` - is <= as_of are returned,
and provisional rows only on request. This is what prevents lookahead: a value cannot be seen
before the moment it existed. A provisional row that was later replaced by its final version is
gone, so an as_of query between the two simply does not see that slot (missing, not leaked).
All SQL is built by SQLAlchemy with bound parameters; filter names come from the dataset registry.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Sequence

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import DerivativeCoverageInterval
from app.derivatives.models import CoverageInterval, as_utc
from app.derivatives.schemas import DATASETS, Dataset, dataset_for

logger = logging.getLogger(__name__)

_MAX_BIND_PARAMS = 30000  # stays below SQLite's 32766 bound-parameter limit per statement
_IGNORED_FOR_CONFLICT = {"received_at", "source"}  # a re-fetch of the same fact is not a conflict


class Knowledge(StrEnum):
    AVAILABLE = "available"  # what the market could know at as_of (available_at <= as_of)
    RECEIVED = "received"  # what this bot had actually received at as_of (received_at <= as_of)


@dataclass(frozen=True, slots=True)
class SaveResult:
    inserted: int = 0
    updated: int = 0  # provisional rows replaced by a newer / final version
    skipped_duplicates: int = 0  # already stored identically, repeated in the batch, or older provisional
    conflicts: int = 0  # a different value for an already final key (not written)


class DerivativesRepository:
    def __init__(self, engine: Engine, *, batch_size: int = 500) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        self._engine = engine
        self._batch_size = batch_size
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def _insert(self):
        return sqlite_insert if self._engine.dialect.name == "sqlite" else pg_insert

    # ------------------------------------------------------------------ write

    def save(self, records: Sequence[Any]) -> SaveResult:
        if not records:
            return SaveResult()
        datasets = {dataset_for(r).name for r in records}
        if len(datasets) != 1:
            raise ValueError(f"one dataset per call, got {sorted(datasets)}")
        ds = DATASETS[datasets.pop()]
        unique: dict[tuple, dict[str, Any]] = {}
        dupes = 0
        for record in records:
            row = record.to_row()
            key = tuple(row[k] for k in ds.key)
            if key in unique:
                dupes += 1
                if row["received_at"] < unique[key]["received_at"]:
                    continue  # keep the most recently received version
            unique[key] = row
        rows = list(unique.values())
        per_statement = max(1, min(self._batch_size, _MAX_BIND_PARAMS // max(1, len(rows[0]))))
        totals = [0, 0, dupes, 0]
        for i in range(0, len(rows), per_statement):
            ins, upd, skip, conf = self._save_chunk(ds, rows[i:i + per_statement])
            totals[0] += ins
            totals[1] += upd
            totals[2] += skip
            totals[3] += conf
        if totals[3]:
            logger.warning("%d %s row(s) conflict with stored final values and were not written", totals[3], ds.name)
        return SaveResult(*totals)

    def _save_chunk(self, ds: Dataset, rows: list[dict[str, Any]]) -> tuple[int, int, int, int]:
        model = ds.model
        key_cols = [getattr(model, k) for k in ds.key]
        inserted = updated = skipped = conflicts = 0
        with self._sessions() as session:
            existing: dict[tuple, Any] = {}
            pairs = {(r["exchange"], r["symbol"]) for r in rows}
            for exchange, symbol in pairs:
                times = [r["slot_time"] for r in rows if r["exchange"] == exchange and r["symbol"] == symbol]
                stmt = select(model).where(model.exchange == exchange, model.symbol == symbol,
                                           model.slot_time >= min(times), model.slot_time <= max(times))
                for obj in session.scalars(stmt):
                    existing[tuple(getattr(obj, c.key) for c in key_cols)] = obj
            new_rows = []
            for row in rows:
                key = tuple(row[k] for k in ds.key)
                current = existing.get(key)
                if current is None:
                    new_rows.append(row)
                elif current.is_final:
                    if _differs(current, row):
                        conflicts += 1
                    else:
                        skipped += 1
                elif row["is_final"] or row["received_at"] > current.received_at:
                    session.execute(update(model).where(model.id == current.id).values(**row))
                    updated += 1
                else:
                    skipped += 1  # an older provisional version
            if new_rows:
                stmt = self._insert()(model).values(new_rows).on_conflict_do_nothing().returning(model.id)
                written = len(session.execute(stmt).all())
                inserted += written
                skipped += len(new_rows) - written  # inserted concurrently by another writer
            session.commit()
        return inserted, updated, skipped, conflicts

    # ------------------------------------------------------------------ read

    def query(self, dataset: str, *, exchange: str, symbol: str, as_of: datetime,
              start: datetime | None = None, end: datetime | None = None,
              knowledge: Knowledge = Knowledge.AVAILABLE, include_provisional: bool = False,
              filters: dict[str, Any] | None = None, limit: int | None = None,
              newest_first: bool = False) -> list[Any]:
        """Rows of one instrument with slot_time in [start, end), as known at ``as_of``."""
        ds = _dataset(dataset)
        model = ds.model
        as_of = as_utc(as_of, "as_of")
        known = model.available_at if Knowledge(knowledge) is Knowledge.AVAILABLE else model.received_at
        stmt = select(model).where(model.exchange == exchange, model.symbol == symbol, known <= as_of)
        if not include_provisional:
            stmt = stmt.where(model.is_final.is_(True))
        if start is not None:
            stmt = stmt.where(model.slot_time >= as_utc(start, "start"))
        if end is not None:
            stmt = stmt.where(model.slot_time < as_utc(end, "end"))
        for name, value in (filters or {}).items():
            if name not in ds.filters:
                raise ValueError(f"filter {name!r} is not allowed for {ds.name}; allowed: {sorted(ds.filters)}")
            stmt = stmt.where(getattr(model, name) == value)
        order = (model.slot_time.desc(), model.id.desc()) if newest_first else (model.slot_time, model.id)
        stmt = stmt.order_by(*order)
        if limit is not None:
            if limit < 1:
                raise ValueError("limit must be >= 1")
            stmt = stmt.limit(limit)
        with self._sessions() as session:
            return list(session.scalars(stmt))

    def latest(self, dataset: str, *, exchange: str, symbol: str, as_of: datetime, **kw: Any) -> Any | None:
        """The newest row (by slot_time) known at ``as_of``, or None. Never a default value."""
        rows = self.query(dataset, exchange=exchange, symbol=symbol, as_of=as_of, newest_first=True, limit=1, **kw)
        return rows[0] if rows else None

    # ------------------------------------------------------------------ coverage

    def save_coverage(self, interval: CoverageInterval) -> str:
        """Insert or extend a coverage interval. Returns 'inserted', 'updated' or 'unchanged'.
        A closed interval is immutable; last_seen_at only moves forward."""
        m = DerivativeCoverageInterval
        with self._sessions() as session:
            current = session.scalars(select(m).where(
                m.exchange == interval.exchange, m.dataset == interval.dataset, m.scope == interval.scope,
                m.source == interval.source, m.started_at == interval.started_at)).first()
            if current is None:
                session.execute(self._insert()(m).values(interval.to_row()).on_conflict_do_nothing())
                session.commit()
                return "inserted"
            if current.ended_at is not None or (interval.last_seen_at <= current.last_seen_at and interval.ended_at is None):
                return "unchanged"
            values: dict[str, Any] = {"last_seen_at": max(current.last_seen_at, interval.last_seen_at)}
            if interval.ended_at is not None:
                values.update(ended_at=max(interval.ended_at, values["last_seen_at"]), end_reason=interval.end_reason)
            session.execute(update(m).where(m.id == current.id).values(**values))
            session.commit()
            return "updated"

    def coverage(self, *, exchange: str, dataset: str, scope: str, start: datetime, end: datetime,
                 as_of: datetime) -> list[CoverageInterval]:
        """Coverage intervals overlapping [start, end) that had started by ``as_of``."""
        m = DerivativeCoverageInterval
        start, end, as_of = as_utc(start, "start"), as_utc(end, "end"), as_utc(as_of, "as_of")
        stmt = (select(m).where(m.exchange == exchange, m.dataset == dataset, m.scope == scope,
                                m.started_at < end, m.started_at <= as_of)
                .order_by(m.started_at))
        with self._sessions() as session:
            out = []
            for r in session.scalars(stmt):
                iv = CoverageInterval(r.exchange, r.dataset, r.scope, r.source, r.started_at, r.last_seen_at,
                                      r.ended_at, r.end_reason)
                if iv.covered_until > start:
                    out.append(iv)
            return out


def _dataset(name: str) -> Dataset:
    if name not in DATASETS:
        raise ValueError(f"unknown dataset {name!r}; known: {sorted(DATASETS)}")
    return DATASETS[name]


def _differs(obj: Any, row: dict[str, Any]) -> bool:
    return any(getattr(obj, k) != v for k, v in row.items() if k not in _IGNORED_FOR_CONFLICT)
