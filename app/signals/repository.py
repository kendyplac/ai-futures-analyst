"""Signal persistence (Stage 11). Signals are append-only: a row is written once and never updated.

Reads are point-in-time by KNOWLEDGE time: a signal exists for a query ``as_of`` only if it was created at or before
it. "Latest" is, per instrument and timeframe, the signal with the newest signal ``as_of`` among those known then.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import Signal

FIELDS = ("exchange", "symbol", "timeframe", "as_of", "created_at", "rules_version", "decision", "score", "quality",
          "input_hash", "inputs", "params", "result")


class QueryTooLarge(ValueError):
    """More rows than ``signal_max_query_items`` fall into the requested window."""


class SignalRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def save(self, row: dict[str, Any]) -> int:
        if set(row) != set(FIELDS):
            raise ValueError(f"signal fields must be exactly {FIELDS}")
        with self._sessions() as session, session.begin():
            signal = Signal(**row)
            session.add(signal)
            session.flush()
            return signal.id

    def get(self, signal_id: int, *, as_of: datetime) -> Signal | None:
        with self._sessions() as session:
            row = session.get(Signal, signal_id)
        return row if row is not None and row.created_at <= as_of else None

    def latest(self, *, as_of: datetime, exchange: str, symbols: Sequence[str] = (), timeframe: str | None = None,
               max_items: int = 20_000) -> list[Signal]:
        query = select(Signal).where(Signal.exchange == exchange, Signal.created_at <= as_of)
        if symbols:
            query = query.where(Signal.symbol.in_(list(symbols)))
        if timeframe:
            query = query.where(Signal.timeframe == timeframe)
        query = query.order_by(Signal.as_of.desc(), Signal.created_at.desc(), Signal.id.desc()).limit(max_items + 1)
        with self._sessions() as session:
            rows = list(session.scalars(query))
        if len(rows) > max_items:
            raise QueryTooLarge(f"more than {max_items} signals: narrow the symbols or timeframe")
        best: dict[tuple[str, str], Signal] = {}
        for r in rows:  # newest first: the first row per instrument wins
            best.setdefault((r.symbol, r.timeframe), r)
        return sorted(best.values(), key=lambda r: (r.symbol, r.timeframe))

    def history(self, *, as_of: datetime, exchange: str, symbol: str, timeframe: str | None, start: datetime,
                end: datetime, decisions: Sequence[str] = (), limit: int = 100,
                offset: int = 0) -> tuple[list[Signal], int]:
        where = [Signal.exchange == exchange, Signal.symbol == symbol, Signal.created_at <= as_of,
                 Signal.as_of >= start, Signal.as_of <= end]
        if timeframe:
            where.append(Signal.timeframe == timeframe)
        if decisions:
            where.append(Signal.decision.in_(list(decisions)))
        with self._sessions() as session:
            total = session.scalar(select(func.count(Signal.id)).where(*where)) or 0
            rows = list(session.scalars(select(Signal).where(*where)
                                        .order_by(Signal.as_of.desc(), Signal.created_at.desc(), Signal.id.desc())
                                        .offset(offset).limit(limit)))
        return rows, int(total)

    def count(self) -> int:
        with self._sessions() as session:
            return session.scalar(select(func.count(Signal.id))) or 0
