"""Read-only backtest API (Stage 13). Runs are started with the CLI only (they are long, and nothing here may
trade): every route is GET and reads stored runs. Conventions are the earlier APIs' (error envelope, exact JSON,
503 without a database)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.backtesting.repository import BacktestRepository
from app.backtesting.views import (
    ParamError,
    analysis_view,
    compare_view,
    config_view,
    decisions_view,
    equity_view,
    metrics_view,
    run_view,
    runs_view,
    trades_view,
    verify_view,
)
from app.database import get_engine
from app.derivatives.api import _error, exact_json

router = APIRouter(prefix="/backtests", tags=["backtests"])
_ID = Annotated[int, Path(ge=1)]
_Scenario = Annotated[str | None, Query(max_length=24, description="cost scenario (default base)")]
_Segment = Annotated[str | None, Query(max_length=16, description=(
    "in_sample (training), validation or out_of_sample (stored name of the later, held-out period of the same "
    "history - NOT an independent out-of-sample test)"))]


def _run(engine: Engine | None, build: Any) -> JSONResponse:
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    try:
        view = build(BacktestRepository(engine))
    except ParamError as exc:
        status = {"not_found": 404, "not_completed": 409}.get(exc.category, 422)
        return _error(status, exc.category, str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"backtest tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    if view is None:
        return _error(404, "not_found", "no such backtest run")
    return JSONResponse(content=exact_json(view))


@router.get("/config")
def backtests_config() -> Any:
    """Engine version, rule versions, default execution model, cost scenarios (assumptions) and limitations."""
    return JSONResponse(content=exact_json(config_view()))


@router.get("/runs")
def backtests_runs(engine: Annotated[Engine | None, Depends(get_engine)],
                   status: Annotated[str | None, Query(max_length=16)] = None,
                   limit: Annotated[int, Query(ge=1, le=200)] = 50,
                   offset: Annotated[int, Query(ge=0, le=100_000)] = 0) -> Any:
    """Stored backtest runs, newest first."""
    return _run(engine, lambda repo: runs_view(repo, status=status, limit=limit, offset=offset))


@router.get("/compare")
def backtests_compare(engine: Annotated[Engine | None, Depends(get_engine)],
                      ids: Annotated[str, Query(max_length=200, description="comma-separated run ids")],
                      scenario: _Scenario = None, segment: _Segment = None) -> Any:
    """Key metrics of several runs side by side, with sample-size and period warnings."""

    def build(repo: BacktestRepository) -> dict[str, Any]:
        try:
            run_ids = [int(x) for x in ids.split(",") if x.strip()]
        except ValueError:
            raise ParamError("invalid_parameter", "ids must be comma-separated integers") from None
        return compare_view(repo, run_ids, scenario=scenario or "base", segment=segment)

    return _run(engine, build)


@router.get("/runs/{run_id}")
def backtests_run(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """One run: configuration, rule versions, parameters, data fingerprint, summary, cost sensitivity."""
    return _run(engine, lambda repo: run_view(repo, run_id))


@router.get("/runs/{run_id}/metrics")
def backtests_metrics(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                      scenario: _Scenario = None, segment: _Segment = None) -> Any:
    """Every metric of one scenario and segment (default: base and the run's LAST segment, stored as out_of_sample:
    a held-out part of the same history, labelled as NOT an independent out-of-sample test)."""
    return _run(engine, lambda repo: metrics_view(repo, run_id, scenario=scenario, segment=segment))


@router.get("/runs/{run_id}/trades")
def backtests_trades(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                     scenario: _Scenario = None, segment: _Segment = None,
                     limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                     offset: Annotated[int, Query(ge=0)] = 0) -> Any:
    """Simulated (hypothetical) trades with every fill, cost and flag."""
    return _run(engine, lambda repo: trades_view(repo, run_id, scenario=scenario, segment=segment, limit=limit,
                                                 offset=offset))


@router.get("/runs/{run_id}/decisions")
def backtests_decisions(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                        symbol: Annotated[str | None, Query(max_length=40)] = None,
                        timeframe: Annotated[str | None, Query(max_length=4)] = None, segment: _Segment = None,
                        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                        offset: Annotated[int, Query(ge=0)] = 0) -> Any:
    """Replayed decisions (signal, risk, counterfactual outcome), NO TRADE included."""
    return _run(engine, lambda repo: decisions_view(repo, run_id, symbol=symbol, timeframe=timeframe,
                                                    segment=segment, limit=limit, offset=offset))


@router.get("/runs/{run_id}/equity")
def backtests_equity(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                     scenario: _Scenario = None, segment: _Segment = None) -> Any:
    """The equity curve (realized and mark-to-market) and the drawdown series."""
    return _run(engine, lambda repo: equity_view(repo, run_id, scenario=scenario, segment=segment))


@router.get("/runs/{run_id}/analysis")
def backtests_analysis(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """Rule analysis on counterfactual outcomes, threshold sweep, walk-forward windows, cost sensitivity."""
    return _run(engine, lambda repo: analysis_view(repo, run_id))


@router.get("/runs/{run_id}/verify")
def backtests_verify(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """Integrity: the stored results re-hash to the run hash and the metrics re-compute from the stored trades."""
    return _run(engine, lambda repo: verify_view(repo, run_id))
