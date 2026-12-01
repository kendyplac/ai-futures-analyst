"""Read-only forward-test (paper trading) API (Stage 14). Every route is GET and reads stored data; freezing a
strategy, starting / stopping a run and the tick are CLI-only. Nothing here can place an order: SIMULATED only."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.database import get_engine
from app.derivatives.api import _error, exact_json
from app.paper_trading import views as v

router = APIRouter(prefix="/paper", tags=["paper-trading"])
_ID = Annotated[int, Path(ge=1)]
_DB = Annotated[Engine | None, Depends(get_engine)]


def _run(engine: Engine | None, build: Any) -> JSONResponse:
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    try:
        view = build(engine)
    except v.ParamError as exc:
        return _error(404 if exc.category == "not_found" else 422, exc.category, str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"paper-trading tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    return JSONResponse(content=exact_json(view))


@router.get("/status")
def paper_status(engine: _DB) -> Any:
    """Active forward runs with their verdict, key metrics and collection health. SIMULATED."""
    return _run(engine, lambda e: v.status_view(e, now=datetime.now(UTC)))


@router.get("/health")
def paper_health(engine: _DB) -> Any:
    """Tick and collection health, data freshness per series, liquidation stream activity."""
    return _run(engine, lambda e: v.health_view(e, now=datetime.now(UTC)))


@router.get("/ticks")
def paper_ticks(engine: _DB, limit: Annotated[int, Query(ge=1, le=500)] = 50) -> Any:
    return _run(engine, lambda e: v.ticks_view(e, limit=limit))


@router.get("/strategies")
def paper_strategies(engine: _DB) -> Any:
    """Stored (immutable) strategy versions and the versions defined in code, with their status."""
    return _run(engine, v.strategies_view)


@router.get("/strategies/{version}")
def paper_strategy(engine: _DB, version: Annotated[str, Path(max_length=48)]) -> Any:
    return _run(engine, lambda e: v.strategy_view(e, version))


@router.get("/runs")
def paper_runs(engine: _DB) -> Any:
    return _run(engine, v.runs_view)


@router.get("/runs/{run_id}")
def paper_run(engine: _DB, run_id: _ID) -> Any:
    return _run(engine, lambda e: v.run_view(e, run_id))


@router.get("/runs/{run_id}/book")
def paper_book(engine: _DB, run_id: _ID, status: Annotated[str | None, Query(max_length=16)] = None) -> Any:
    """The SIMULATED book: paper positions (default: open) with their append-only events. Named ``book`` so no
    route ever looks like an exchange position or order endpoint (guarded by the API safety tests)."""
    return _run(engine, lambda e: v.positions_view(e, run_id, status=status))


@router.get("/runs/{run_id}/trades")
def paper_trades(engine: _DB, run_id: _ID) -> Any:
    return _run(engine, lambda e: v.trades_view(e, run_id))


@router.get("/runs/{run_id}/decisions")
def paper_decisions(engine: _DB, run_id: _ID, outcome: Annotated[str | None, Query(max_length=8)] = None,
                    symbol: Annotated[str | None, Query(max_length=40)] = None,
                    timeframe: Annotated[str | None, Query(max_length=4)] = None,
                    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                    offset: Annotated[int, Query(ge=0)] = 0) -> Any:
    return _run(engine, lambda e: v.decisions_view(e, run_id, outcome=outcome, symbol=symbol, timeframe=timeframe,
                                                   limit=limit, offset=offset))


@router.get("/runs/{run_id}/no-trade")
def paper_no_trade(engine: _DB, run_id: _ID) -> Any:
    return _run(engine, lambda e: v.no_trade_view(e, run_id))


@router.get("/runs/{run_id}/metrics")
def paper_metrics(engine: _DB, run_id: _ID) -> Any:
    return _run(engine, lambda e: v.metrics_view(e, run_id))


@router.get("/runs/{run_id}/breakdown")
def paper_breakdown(engine: _DB, run_id: _ID) -> Any:
    return _run(engine, lambda e: v.breakdown_view(e, run_id))


@router.get("/runs/{run_id}/equity")
def paper_equity(engine: _DB, run_id: _ID) -> Any:
    return _run(engine, lambda e: v.equity_view(e, run_id))


@router.get("/runs/{run_id}/evaluation")
def paper_evaluation(engine: _DB, run_id: _ID) -> Any:
    """The verdict against the pre-defined thresholds (INSUFFICIENT DATA until they are met; never a promotion)."""
    return _run(engine, lambda e: v.evaluation_view(e, run_id, now=datetime.now(UTC)))
