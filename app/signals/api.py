"""Read-only signals API (Stages 11-12; timeframes 5m, 15m, 1H, 4H). Reads stored signals only - generation is a
separate operation (the CLI).

Conventions are the earlier APIs' (``_error`` envelope, exact JSON, ``as_of`` with a timezone and never in the future,
503 without a database). A signal exists for an ``as_of`` only from its creation.
"""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.database import get_engine
from app.derivatives.api import _error, _resolve_as_of, exact_json
from app.signals.repository import QueryTooLarge, SignalRepository
from app.signals.service import InvalidRequest, check_timeframe, parse_symbols
from app.signals.views import (
    ParamError,
    explanation_view,
    history_view,
    latest_view,
    parse_decisions,
    rules_view,
    signal_view,
    verify_view,
)

router = APIRouter(prefix="/signals", tags=["signals"])
_AS_OF = Query(description="ISO time with timezone; default now; never in the future")
_Timeframe = Annotated[str | None, Query(max_length=4, description="5m, 15m, 1H or 4H (1h / 4h accepted)")]
_ID = Annotated[int, Path(ge=1)]


def _run(build: Any) -> JSONResponse:
    try:
        view = build()
    except (ParamError, InvalidRequest) as exc:
        return _error(422, exc.category, str(exc))
    except QueryTooLarge as exc:
        return _error(422, "invalid_parameter", str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"signal table unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    if view is None:
        return _error(404, "not_found", "no such signal known at as_of")
    return JSONResponse(content=exact_json(view))


def _ready(as_of: datetime | None, engine: Engine | None) -> tuple[datetime | None, JSONResponse | None]:
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return None, err
    if engine is None:
        return None, _error(503, "database_not_configured", "No database is configured.")
    return as_of, None


@router.get("/latest")
def signals_latest(
    engine: Annotated[Engine | None, Depends(get_engine)],
    symbols: Annotated[str | None, Query(max_length=2000, description="comma-separated OKX USDT perpetuals")] = None,
    timeframe: _Timeframe = None,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """The newest stored signal per instrument and timeframe known at ``as_of``. Not a trade instruction."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err

    def build() -> dict[str, Any]:
        syms = parse_symbols(symbols, get_settings()) if symbols else []
        return latest_view(SignalRepository(engine), get_settings(), as_of=as_of, symbols=syms,
                           timeframe=check_timeframe(timeframe) if timeframe else None)

    return _run(build)


@router.get("/history")
def signals_history(
    engine: Annotated[Engine | None, Depends(get_engine)],
    symbol: Annotated[str, Query(max_length=40)],
    timeframe: _Timeframe = None,
    start: Annotated[datetime | None, Query(description="signal as_of from (default end - 7 days)")] = None,
    end: Annotated[datetime | None, Query(description="signal as_of until (default as_of)")] = None,
    decision: Annotated[str | None, Query(max_length=40, description="LONG, SHORT, NO_TRADE (comma-separated)")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Stored signals of one instrument, newest first."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err

    def build() -> dict[str, Any]:
        sym = parse_symbols(symbol, get_settings())
        if len(sym) != 1:
            raise InvalidRequest("invalid_symbol", "give exactly one symbol")
        return history_view(SignalRepository(engine), get_settings(), as_of=as_of, symbol=sym[0],
                            timeframe=check_timeframe(timeframe) if timeframe else None, start=start, end=end,
                            decisions=parse_decisions(decision), limit=limit, offset=offset)

    return _run(build)


@router.get("/rules")
def signals_rules(timeframe: _Timeframe = None) -> Any:
    """The rules a new signal would use: version, weights, caution penalties and thresholds (default: the 1H / 4H
    rules; ``timeframe=5m`` or ``15m``: the experimental short-timeframe rules)."""
    try:
        tf = check_timeframe(timeframe) if timeframe else None
    except InvalidRequest as exc:
        return _error(422, exc.category, str(exc))
    return JSONResponse(content=exact_json(rules_view(get_settings(), tf)))


@router.get("/{signal_id}")
def signals_one(signal_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                as_of: Annotated[datetime | None, _AS_OF] = None) -> Any:
    """One stored signal with its full result, parameters and input snapshot."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: signal_view(SignalRepository(engine), signal_id, as_of=as_of))


@router.get("/{signal_id}/explanation")
def signals_explanation(signal_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                        as_of: Annotated[datetime | None, _AS_OF] = None) -> Any:
    """Why this decision: components, positive / negative / neutral / missing factors, risks, NO TRADE reasons."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: explanation_view(SignalRepository(engine), signal_id, as_of=as_of))


@router.get("/{signal_id}/verify")
def signals_verify(signal_id: _ID, engine: Annotated[Engine | None, Depends(get_engine)],
                   as_of: Annotated[datetime | None, _AS_OF] = None) -> Any:
    """Re-compute the signal from its stored inputs and parameters with its own rules version and compare."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: verify_view(SignalRepository(engine), signal_id, as_of=as_of))
