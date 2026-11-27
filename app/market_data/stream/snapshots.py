"""Persistence of the stream status snapshot (one row per exchange)."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import StreamSnapshot


class SnapshotRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def save(self, exchange: str, payload: dict[str, Any], now: datetime | None = None) -> None:
        insert = sqlite_insert if self._engine.dialect.name == "sqlite" else pg_insert
        stmt = insert(StreamSnapshot).values(
            exchange=exchange, updated_at=now or datetime.now(UTC), payload=payload
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["exchange"],
            set_={"updated_at": stmt.excluded.updated_at, "payload": stmt.excluded.payload},
        )
        with self._sessions() as session:
            session.execute(stmt)
            session.commit()

    def load(self, exchange: str) -> tuple[dict[str, Any], datetime] | None:
        with self._sessions() as session:
            row = session.scalars(
                select(StreamSnapshot).where(StreamSnapshot.exchange == exchange)
            ).first()
        return None if row is None else (row.payload, row.updated_at)
