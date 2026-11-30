"""Read-only macro calendar API (Stage 9). Reads the database only - it never fetches a source.

Conventions are the derivatives / news APIs' (``_error`` envelope, exact JSON, ``as_of`` with a timezone and never
in the future, 503 without a database). Lists are bounded (``limit`` <= 500, ``offset`` <= 10000) and sorted by
scheduled time; a fixed ``as_of`` makes paging stable because nothing seen later can appear in it.
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.database import get_engine
from app.derivatives.api import _error, _resolve_as_of, exact_json
from app.macro.analysis import CATEGORIES, IMPORTANCE
from app.macro.repository import MacroRepository, QueryTooLarge
from app.macro.risk import STATUSES
from app.macro.views import (
    COUNTRIES,
    MAX_UPCOMING_HOURS,
    EventQuery,
    ParamError,
    check_page,
    event_view,
    event_window,
    events_view,
    parse_importance,
    parse_list,
    risk_view,
    sources_view,
    summary_view,
    upcoming_view,
)

router = APIRouter(prefix="/macro", tags=["macro"])
_AS_OF = Query(description="ISO time with timezone; default now; never in the future")
_Csv = Annotated[str | None, Query(max_length=400, description="comma-separated")]
_Limit = Annotated[int, Query(ge=1, le=500)]
_Offset = Annotated[int, Query(ge=0, le=10_000)]


def _run(build: Any) -> JSONResponse:
    try:
        view = build()
    except ParamError as exc:
        return _error(422, exc.category, str(exc))
    except QueryTooLarge as exc:
        return _error(422, "invalid_parameter", str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"macro tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    if view is None:
        return _error(404, "not_found", "no such macro event known at as_of")
    return JSONResponse(content=exact_json(view))


def _ready(as_of: datetime | None, engine: Engine | None) -> tuple[datetime | None, JSONResponse | None]:
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return None, err
    if engine is None:
        return None, _error(503, "database_not_configured", "No database is configured.")
    return as_of, None


@router.get("/events")
def macro_events(
    engine: Annotated[Engine | None, Depends(get_engine)],
    start: Annotated[datetime | None, Query(description="scheduled at or after (ISO with timezone); "
                                                        "default as_of - 7 days")] = None,
    end: Annotated[datetime | None, Query(description="scheduled before (ISO with timezone); default as_of + 30 days; "
                                                      "the window spans at most 366 days")] = None,
    category: _Csv = None,
    country: _Csv = None,
    importance: _Csv = None,
    status: _Csv = None,
    limit: _Limit = 100,
    offset: _Offset = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Macro events scheduled in [start, end) as known at ``as_of``, with status and risk. Not a signal."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err

    def build() -> dict[str, Any]:
        lo, hi = event_window(as_of, start, end)
        q = EventQuery(as_of=as_of, start=lo, end=hi, categories=parse_list(category, CATEGORIES, "category"),
                       countries=parse_list(country, COUNTRIES, "country"),
                       importance=parse_list(importance, IMPORTANCE, "importance"),
                       statuses=parse_list(status, STATUSES, "status"), limit=limit, offset=offset)
        return events_view(MacroRepository(engine), get_settings(), q)

    return _run(build)


@router.get("/events/{event_id}")
def macro_event(
    event_id: Annotated[int, Path(ge=1)],
    engine: Annotated[Engine | None, Depends(get_engine)],
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """One event as known at ``as_of`` with its visible revision history."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: event_view(MacroRepository(engine), get_settings(), event_id, as_of))


@router.get("/upcoming")
def macro_upcoming(
    engine: Annotated[Engine | None, Depends(get_engine)],
    hours: Annotated[int, Query(ge=1, le=MAX_UPCOMING_HOURS)] = 168,
    min_importance: Annotated[str, Query(description="low | medium | high | critical")] = "medium",
    category: _Csv = None,
    country: _Csv = None,
    limit: _Limit = 100,
    offset: _Offset = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Events still ahead within ``hours`` of ``as_of`` (upcoming or delayed), soonest first."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err

    def build() -> dict[str, Any]:
        check_page(limit, offset)
        return upcoming_view(MacroRepository(engine), get_settings(), as_of=as_of, hours=hours,
                             min_importance=parse_importance(min_importance),
                             categories=parse_list(category, CATEGORIES, "category"),
                             countries=parse_list(country, COUNTRIES, "country"), limit=limit, offset=offset)

    return _run(build)


@router.get("/risk")
def macro_risk(
    engine: Annotated[Engine | None, Depends(get_engine)],
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Event risk at ``as_of`` with every component and its basis (versioned contract). Direction is always
    unknown; this is not a signal."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: risk_view(MacroRepository(engine), get_settings(), as_of=as_of))


@router.get("/summary")
def macro_summary(
    engine: Annotated[Engine | None, Depends(get_engine)],
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """The calendar ahead of ``as_of`` (``days``), the last 24 h of releases and the current risk headline."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: summary_view(MacroRepository(engine), get_settings(), as_of=as_of, days=days))


@router.get("/sources")
def macro_sources(engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """The verified sources with their current collection state and health, and the unavailable ones."""
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    return _run(lambda: sources_view(MacroRepository(engine), get_settings(), now=datetime.now(UTC)))
