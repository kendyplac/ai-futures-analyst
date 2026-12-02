"""Read-only research API (Stage 13.5). Collections and experiments are started with the CLI only; every route here
is GET and reads stored data. Conventions are the earlier APIs' (error envelope, exact JSON, 503 without a
database)."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.database import get_engine
from app.derivatives.api import _error, exact_json
from app.research.views import (
    ParamError,
    collection_view,
    collections_view,
    coverage_view,
    experiment_view,
    experiments_view,
    factors_view,
    oi_check_view,
    protocol_view,
)
from app.signals.service import InvalidRequest, parse_symbols

router = APIRouter(prefix="/research", tags=["research"])
_ID = Annotated[int, Path(ge=1)]


def _run(engine: Engine | None, build: Any) -> JSONResponse:
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    try:
        view = build(engine)
    except (ParamError, InvalidRequest) as exc:
        status = {"not_found": 404, "not_completed": 409}.get(exc.category, 422)
        return _error(status, exc.category, str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"research tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    if view is None:
        return _error(404, "not_found", "not found")
    return JSONResponse(content=exact_json(view))


@router.get("/protocol")
def research_protocol() -> Any:
    """The pre-registered experiment protocol, the experiments and what was deliberately not tested."""
    return JSONResponse(content=exact_json(protocol_view()))


@router.get("/coverage")
def research_coverage(engine: Annotated[Engine | None, Depends(get_engine)],
                      symbols: Annotated[str, Query(max_length=400)] = "BTC-USDT-SWAP,ETH-USDT-SWAP") -> Any:
    """Stored history per symbol, timeframe and source: span, bars, missing bars, gap %, quality warnings."""
    return _run(engine, lambda e: coverage_view(e, symbols=parse_symbols(symbols, get_settings()),
                                                now=datetime.now(UTC)))


@router.get("/oi-4h-check")
def research_oi_check(engine: Annotated[Engine | None, Depends(get_engine)],
                      symbol: Annotated[str, Query(max_length=40)] = "BTC-USDT-SWAP",
                      days: Annotated[int, Query(ge=1, le=366)] = 30) -> Any:
    """4H open interest derived from 1H observations, compared with the native OKX 4H series."""
    def build(e: Engine) -> dict[str, Any]:
        sym = parse_symbols(symbol, get_settings())
        if len(sym) != 1:
            raise ParamError("invalid_symbol", "give exactly one symbol")
        return oi_check_view(e, symbol=sym[0], days=days, as_of=datetime.now(UTC))

    return _run(engine, build)


@router.get("/collections")
def research_collections(engine: Annotated[Engine | None, Depends(get_engine)],
                         limit: Annotated[int, Query(ge=1, le=200)] = 50) -> Any:
    """Planned collection runs with their status and progress counts."""
    return _run(engine, lambda e: collections_view(e, limit=limit))


@router.get("/collections/{run_id}")
def research_collection(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """One collection run: every item with its window, status, inserted rows, source and the gaps after it."""
    return _run(engine, lambda e: collection_view(e, run_id))


@router.get("/experiments")
def research_experiments(engine: Annotated[Engine | None, Depends(get_engine)],
                         run_id: Annotated[int | None, Query(ge=1)] = None,
                         limit: Annotated[int, Query(ge=1, le=500)] = 100) -> Any:
    """Stored experiments (newest first), optionally of one backtest run."""
    return _run(engine, lambda e: experiments_view(e, run_id=run_id, limit=limit))


@router.get("/experiments/{experiment_id}")
def research_experiment(experiment_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """One experiment: hypothesis, fixed parameters, protocol, training / validation results, verdict."""
    return _run(engine, lambda e: experiment_view(e, experiment_id))


@router.get("/factors/{run_id}")
def research_factors(run_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                     segment: Annotated[str | None, Query(max_length=16)] = None) -> Any:
    """Baseline research trades of a run grouped by factor (training segment by default; never out-of-sample)."""
    return _run(engine, lambda e: factors_view(e, run_id, segment=segment))


def _universe(stage: int | None, symbols: str | None) -> list[str]:
    from app.research.instruments import InstrumentError, symbols_for

    try:
        return symbols_for(stage, parse_symbols(symbols, get_settings()) if symbols else None)
    except InstrumentError as exc:
        raise ParamError("invalid_parameter", str(exc)) from None


@router.get("/instruments")
def research_instruments(engine: Annotated[Engine | None, Depends(get_engine)],
                         stage: Annotated[int | None, Query(ge=5, le=15)] = None,
                         symbols: Annotated[str | None, Query(max_length=400)] = None) -> Any:
    """The latest STORED instrument check per symbol (Stage 14.1): contract specification, spread, measured cost of
    market orders from order-book snapshots vs the cost assumptions. Never calls the exchange (checks are CLI-only)."""
    from app.research.instruments import checks_view

    return _run(engine, lambda e: checks_view(e, symbols=_universe(stage, symbols)))


@router.get("/readiness")
def research_readiness(engine: Annotated[Engine | None, Depends(get_engine)],
                       stage: Annotated[int | None, Query(ge=5, le=15)] = None,
                       symbols: Annotated[str | None, Query(max_length=400)] = None) -> Any:
    """Per-coin admission for SIMULATED paper trading under rules fixed in advance (data and instrument quality only;
    backtest and paper results are reported, never used to admit a coin)."""
    from app.research.instruments import readiness_view

    return _run(engine, lambda e: readiness_view(e, symbols=_universe(stage, symbols), now=datetime.now(UTC)))
