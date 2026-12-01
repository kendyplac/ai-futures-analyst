"""Risk assessment persistence (Stage 12.5). Append-only: a row is written once and never updated; the assessed signal
row is only referenced, never modified.

Reads are point-in-time by KNOWLEDGE time: an assessment exists for a query ``as_of`` only if it was created at or
before it. "Latest" is, per instrument and timeframe, the assessment with the newest assessment ``as_of`` known then.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import RiskAssessment

FIELDS = ("signal_id", "exchange", "symbol", "timeframe", "signal_decision", "direction", "as_of", "signal_as_of",
          "created_at", "rules_version", "decision", "entry_reference", "stop_loss", "stop_distance", "take_profits",
          "sizing_inputs", "sizing", "quantity", "notional", "leverage", "margin_estimate", "block_reasons",
          "input_hash", "inputs", "params", "result")


class QueryTooLarge(ValueError):
    """More rows than ``risk_max_query_items`` fall into the requested window."""


class RiskRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def save(self, row: dict[str, Any]) -> int:
        if set(row) != set(FIELDS):
            raise ValueError(f"risk assessment fields must be exactly {FIELDS}")
        with self._sessions() as session, session.begin():
            assessment = RiskAssessment(**row)
            session.add(assessment)
            session.flush()
            return assessment.id

    def get(self, assessment_id: int, *, as_of: datetime) -> RiskAssessment | None:
        with self._sessions() as session:
            row = session.get(RiskAssessment, assessment_id)
        return row if row is not None and row.created_at <= as_of else None

    def for_signal(self, signal_id: int, *, as_of: datetime, limit: int = 100) -> list[RiskAssessment]:
        query = (select(RiskAssessment).where(RiskAssessment.signal_id == signal_id, RiskAssessment.created_at <= as_of)
                 .order_by(RiskAssessment.as_of.desc(), RiskAssessment.created_at.desc(), RiskAssessment.id.desc())
                 .limit(limit))
        with self._sessions() as session:
            return list(session.scalars(query))

    def latest(self, *, as_of: datetime, exchange: str, symbols: Sequence[str] = (), timeframe: str | None = None,
               max_items: int = 20_000) -> list[RiskAssessment]:
        query = select(RiskAssessment).where(RiskAssessment.exchange == exchange, RiskAssessment.created_at <= as_of)
        if symbols:
            query = query.where(RiskAssessment.symbol.in_(list(symbols)))
        if timeframe:
            query = query.where(RiskAssessment.timeframe == timeframe)
        query = query.order_by(RiskAssessment.as_of.desc(), RiskAssessment.created_at.desc(),
                               RiskAssessment.id.desc()).limit(max_items + 1)
        with self._sessions() as session:
            rows = list(session.scalars(query))
        if len(rows) > max_items:
            raise QueryTooLarge(f"more than {max_items} risk assessments: narrow the symbols or timeframe")
        best: dict[tuple[str, str], RiskAssessment] = {}
        for r in rows:  # newest first: the first row per instrument wins
            best.setdefault((r.symbol, r.timeframe), r)
        return sorted(best.values(), key=lambda r: (r.symbol, r.timeframe))

    def history(self, *, as_of: datetime, exchange: str, symbol: str, timeframe: str | None, start: datetime,
                end: datetime, decisions: Sequence[str] = (), limit: int = 100,
                offset: int = 0) -> tuple[list[RiskAssessment], int]:
        where = [RiskAssessment.exchange == exchange, RiskAssessment.symbol == symbol,
                 RiskAssessment.created_at <= as_of, RiskAssessment.as_of >= start, RiskAssessment.as_of <= end]
        if timeframe:
            where.append(RiskAssessment.timeframe == timeframe)
        if decisions:
            where.append(RiskAssessment.decision.in_(list(decisions)))
        with self._sessions() as session:
            total = session.scalar(select(func.count(RiskAssessment.id)).where(*where)) or 0
            rows = list(session.scalars(select(RiskAssessment).where(*where)
                                        .order_by(RiskAssessment.as_of.desc(), RiskAssessment.created_at.desc(),
                                                  RiskAssessment.id.desc())
                                        .offset(offset).limit(limit)))
        return rows, int(total)

    def count(self) -> int:
        with self._sessions() as session:
            return session.scalar(select(func.count(RiskAssessment.id))) or 0
