"""Derivatives persistence: atomic, idempotent batch upserts and point-in-time reads. No network access.

Write rules (``save``):
* records are validated domain objects (app.derivatives.models); rows are built from them only;
  every ExactDecimal value is checked to fit its column BEFORE any database work;
* ONE call = ONE transaction: either every row of the call is applied or none is (any error rolls
  the whole call back and is re-raised); batch_size only splits the SQL statements;
* duplicates inside a batch collapse to the most recently received one;
* the write itself is an atomic upsert: ``INSERT ... ON CONFLICT (natural key) DO UPDATE ... WHERE
  stored.is_final IS FALSE AND (incoming.is_final OR incoming.received_at > stored.received_at)``.
  A FINAL row is therefore never overwritten, a PROVISIONAL row is always replaced by a newer or
  final version - also when another writer inserted it a moment earlier (no lost final update);
* the result is classified from what is actually stored afterwards (see SaveResult).

Read rules (``query`` / ``latest``): ``as_of`` is mandatory. AVAILABLE (default) returns rows with
``available_at <= as_of``; RECEIVED ("what the bot had") additionally requires
``received_at <= as_of`` - both conditions, so neither mode can return a value before it existed.
Provisional rows only on request. Each dataset has required filters (schemas.Dataset) so that
different measurements (funding estimate vs settled rate, long/short metrics, OI sources and
periods) are never mixed into one "latest" value. Rows are ordered by time and id only - never by a
numeric (ExactDecimal) column, which SQLite stores as text. Bound parameters only; filter names
come from the dataset registry.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Sequence

from sqlalchemy import Engine, and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import DerivativeCoverageInterval
from app.database.types import ExactDecimal, fit_decimal
from app.derivatives.models import CoverageInterval, as_utc
from app.derivatives.schemas import DATASETS, Dataset, dataset_for

logger = logging.getLogger(__name__)

_MAX_BIND_PARAMS = 30000  # stays below SQLite's 32766 bound-parameter limit per statement
_IGNORED_FOR_CONFLICT = {"received_at", "source"}  # a re-fetch of the same fact is not a conflict
ORDER_COLUMNS = ("slot_time", "id")  # the only columns reads are ordered by (time, never numbers)


class Knowledge(StrEnum):
    AVAILABLE = "available"  # what the market could know at as_of (available_at <= as_of)
    RECEIVED = "received"  # what this bot had at as_of (received_at <= as_of AND available_at <= as_of)


@dataclass(frozen=True, slots=True)
class SaveResult:
    """Outcome per unique row of one save() call, from the state stored after the call.

    * inserted - this version is stored and no row existed for the key when the call looked;
    * updated - this version replaced a stored provisional row;
    * skipped_duplicates - repeated in the batch, or identical to what is stored;
    * skipped_stale - a provisional version older than what is stored (incl. after the final one):
      expected with out-of-order fetches, not an error;
    * conflicts - a final version that differs from the stored final one (not written; logged).
    """

    inserted: int = 0
    updated: int = 0
    skipped_duplicates: int = 0
    conflicts: int = 0
    skipped_stale: int = 0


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
        counts = {"inserted": 0, "updated": 0, "skipped_duplicates": 0, "conflicts": 0, "skipped_stale": 0}
        for record in records:
            row = record.to_row()
            key = tuple(row[k] for k in ds.key)
            if key in unique:
                counts["skipped_duplicates"] += 1
                if row["received_at"] < unique[key]["received_at"]:
                    continue  # keep the most recently received version
            unique[key] = row
        rows = list(unique.values())
        _validate_numbers(ds, rows)  # nothing touches the database if any value would not fit exactly
        per_statement = max(1, min(self._batch_size, _MAX_BIND_PARAMS // max(1, len(rows[0]))))
        with self._sessions() as session:
            try:
                for i in range(0, len(rows), per_statement):
                    self._save_chunk(session, ds, rows[i:i + per_statement], counts)
                session.commit()
            except BaseException:
                session.rollback()  # all or nothing for the whole call
                raise
        if counts["conflicts"]:
            logger.warning("%d %s row(s) differ from stored final values and were not written",
                           counts["conflicts"], ds.name)
        if counts["skipped_stale"]:
            logger.debug("%d stale %s row(s) skipped", counts["skipped_stale"], ds.name)
        return SaveResult(**counts)

    def _stored(self, session: Session, ds: Dataset, rows: list[dict[str, Any]]) -> dict[tuple, Any]:
        model = ds.model
        out: dict[tuple, Any] = {}
        for exchange, symbol in {(r["exchange"], r["symbol"]) for r in rows}:
            times = [r["slot_time"] for r in rows if r["exchange"] == exchange and r["symbol"] == symbol]
            stmt = select(model).where(model.exchange == exchange, model.symbol == symbol,
                                       model.slot_time >= min(times), model.slot_time <= max(times))
            for obj in session.scalars(stmt.execution_options(populate_existing=True)):
                out[tuple(getattr(obj, k) for k in ds.key)] = obj
        return out

    def _save_chunk(self, session: Session, ds: Dataset, rows: list[dict[str, Any]], counts: dict[str, int]) -> None:
        before = {k: (obj.id, obj.is_final, obj.received_at) for k, obj in self._stored(session, ds, rows).items()}
        written_ids = set(session.execute(self._upsert(ds, rows)).scalars())
        after = self._stored(session, ds, rows)
        for row in rows:
            key = tuple(row[k] for k in ds.key)
            stored = after[key]
            if stored.id in written_ids:  # this call's version is what is stored now
                counts["inserted" if key not in before else "updated"] += 1
            elif stored.is_final and not row["is_final"]:
                counts["skipped_stale"] += 1  # a provisional version after the final one
            elif _differs(stored, row, ds.ignored_for_conflict):
                counts["conflicts" if stored.is_final else "skipped_stale"] += 1
            else:
                counts["skipped_duplicates"] += 1

    def _upsert(self, ds: Dataset, rows: list[dict[str, Any]]):
        model = ds.model
        stmt = self._insert()(model).values(rows)
        new = stmt.excluded
        replace = {c: getattr(new, c) for c in rows[0] if c not in ds.key}
        only_provisional = and_(model.is_final.is_(False),
                                or_(new.is_final.is_(True), new.received_at > model.received_at))
        return (stmt.on_conflict_do_update(index_elements=list(ds.key), set_=replace, where=only_provisional)
                .returning(model.id))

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
        filters = dict(filters or {})
        missing = [f for f in ds.required_filters if f not in filters]
        if missing:
            raise ValueError(f"ambiguous {ds.name} query: filters {missing} are required "
                             f"(rows that differ in them are different measurements)")
        stmt = select(model).where(model.exchange == exchange, model.symbol == symbol, model.available_at <= as_of)
        if Knowledge(knowledge) is Knowledge.RECEIVED:
            stmt = stmt.where(model.received_at <= as_of)
        if not include_provisional:
            stmt = stmt.where(model.is_final.is_(True))
        if start is not None:
            stmt = stmt.where(model.slot_time >= as_utc(start, "start"))
        if end is not None:
            stmt = stmt.where(model.slot_time < as_utc(end, "end"))
        for name, value in filters.items():
            if name not in ds.filters:
                raise ValueError(f"filter {name!r} is not allowed for {ds.name}; allowed: {sorted(ds.filters)}")
            stmt = stmt.where(getattr(model, name) == value)
        cols = [getattr(model, c) for c in ORDER_COLUMNS]
        stmt = stmt.order_by(*[c.desc() for c in cols] if newest_first else cols)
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
        """Coverage intervals overlapping [start, end), as known at ``as_of``.

        Nothing learned after as_of is returned: last_seen_at is capped at as_of, and an interval
        that ended after as_of is returned as still open (no ended_at, no end_reason).
        """
        m = DerivativeCoverageInterval
        start, end, as_of = as_utc(start, "start"), as_utc(end, "end"), as_utc(as_of, "as_of")
        stmt = (select(m).where(m.exchange == exchange, m.dataset == dataset, m.scope == scope,
                                m.started_at < end, m.started_at <= as_of)
                .order_by(m.started_at))
        with self._sessions() as session:
            out = []
            for r in session.scalars(stmt):
                ended = r.ended_at if r.ended_at is not None and r.ended_at <= as_of else None
                iv = CoverageInterval(r.exchange, r.dataset, r.scope, r.source, r.started_at,
                                      min(r.last_seen_at, as_of), ended, r.end_reason if ended else None)
                if iv.covered_until > start:
                    out.append(iv)
            return out


def _dataset(name: str) -> Dataset:
    if name not in DATASETS:
        raise ValueError(f"unknown dataset {name!r}; known: {sorted(DATASETS)}")
    return DATASETS[name]


def _validate_numbers(ds: Dataset, rows: list[dict[str, Any]]) -> None:
    decimal_cols = [(c.name, c.type) for c in ds.model.__table__.columns if isinstance(c.type, ExactDecimal)]
    for row in rows:
        for name, typ in decimal_cols:
            value = row.get(name)
            if value is not None:
                try:
                    fit_decimal(value, typ.precision, typ.scale)
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"{ds.name}.{name}: {exc}") from None


def _differs(obj: Any, row: dict[str, Any], also_ignored: frozenset[str] = frozenset()) -> bool:
    return any(getattr(obj, k) != v for k, v in row.items() if k not in _IGNORED_FOR_CONFLICT and k not in also_ignored)
