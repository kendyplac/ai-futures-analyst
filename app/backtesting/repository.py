"""Backtest persistence (Stage 13). A run row is created as ``running``; its decisions, trades and results are written
in ONE transaction that also marks it ``completed`` - only from ``running``. A completed (or failed / interrupted)
run is never updated again: there is no update or delete method.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import BacktestDecision, BacktestRun, BacktestTrade

RUN_FIELDS = ("created_at", "status", "engine_version", "start_at", "end_at", "symbols", "timeframes", "config",
              "config_hash", "rules_versions", "parameters", "data_fingerprint")


class RunNotRunning(RuntimeError):
    """The run is not in the ``running`` state: completed runs are immutable."""


class BacktestRepository:
    def __init__(self, engine: Engine) -> None:
        self._sessions: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    def create(self, row: dict[str, Any]) -> int:
        if set(row) != set(RUN_FIELDS) or row["status"] != "running":
            raise ValueError(f"a new run needs exactly {RUN_FIELDS} with status running")
        with self._sessions() as session, session.begin():
            run = BacktestRun(**row)
            session.add(run)
            session.flush()
            return run.id

    def complete(self, run_id: int, *, completed_at: datetime, decisions: list[dict[str, Any]],
                 trades: list[dict[str, Any]], summary: dict[str, Any], result: dict[str, Any], run_hash: str,
                 data_fingerprint: dict[str, Any]) -> None:
        with self._sessions() as session, session.begin():
            done = session.execute(update(BacktestRun).where(BacktestRun.id == run_id, BacktestRun.status == "running")
                                   .values(status="completed", completed_at=completed_at, summary=summary,
                                           data_fingerprint=data_fingerprint,
                                           result=result, run_hash=run_hash, decisions_count=len(decisions),
                                           trades_count=len(trades)))
            if done.rowcount != 1:
                raise RunNotRunning(f"run {run_id} is not running: completed runs are immutable")
            session.add_all(BacktestDecision(run_id=run_id, **d) for d in decisions)
            session.add_all(BacktestTrade(run_id=run_id, **t) for t in trades)

    def abort(self, run_id: int, *, status: str, error: str, at: datetime) -> bool:
        if status not in ("failed", "interrupted"):
            raise ValueError("status must be failed or interrupted")
        with self._sessions() as session, session.begin():
            done = session.execute(update(BacktestRun).where(BacktestRun.id == run_id, BacktestRun.status == "running")
                                   .values(status=status, error=error[:2000], completed_at=at))
            return done.rowcount == 1

    def get(self, run_id: int) -> BacktestRun | None:
        with self._sessions() as session:
            return session.get(BacktestRun, run_id)

    def runs(self, *, status: str | None = None, limit: int = 50, offset: int = 0) -> tuple[list[BacktestRun], int]:
        where = [BacktestRun.status == status] if status else []
        with self._sessions() as session:
            total = session.scalar(select(func.count(BacktestRun.id)).where(*where)) or 0
            rows = list(session.scalars(select(BacktestRun).where(*where)
                                        .order_by(BacktestRun.created_at.desc(), BacktestRun.id.desc())
                                        .offset(offset).limit(limit)))
        return rows, int(total)

    def decisions(self, run_id: int, *, limit: int | None = None, offset: int = 0, symbol: str | None = None,
                  timeframe: str | None = None, segment: str | None = None) -> tuple[list[BacktestDecision], int]:
        where = [BacktestDecision.run_id == run_id]
        for col, value in ((BacktestDecision.symbol, symbol), (BacktestDecision.timeframe, timeframe),
                           (BacktestDecision.segment, segment)):
            if value:
                where.append(col == value)
        query = select(BacktestDecision).where(*where).order_by(BacktestDecision.seq).offset(offset)
        with self._sessions() as session:
            total = session.scalar(select(func.count(BacktestDecision.id)).where(*where)) or 0
            rows = list(session.scalars(query.limit(limit) if limit else query))
        return rows, int(total)

    def trades(self, run_id: int, *, scenario: str | None = None, segment: str | None = None,
               limit: int | None = None, offset: int = 0) -> tuple[list[BacktestTrade], int]:
        where = [BacktestTrade.run_id == run_id]
        if scenario:
            where.append(BacktestTrade.scenario == scenario)
        if segment:
            where.append(BacktestTrade.segment == segment)
        query = (select(BacktestTrade).where(*where)
                 .order_by(BacktestTrade.scenario, BacktestTrade.segment, BacktestTrade.seq).offset(offset))
        with self._sessions() as session:
            total = session.scalar(select(func.count(BacktestTrade.id)).where(*where)) or 0
            rows = list(session.scalars(query.limit(limit) if limit else query))
        return rows, int(total)
