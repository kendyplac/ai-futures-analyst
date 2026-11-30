"""Read-only AI analyst API (Stage 10). Reads the database only - it never calls the language model (model requests
are made by the CLI, deliberately and within the cost limits).

Conventions are the derivatives / news / macro APIs' (``_error`` envelope, exact JSON, ``as_of`` with a timezone and
never in the future, 503 without a database). Lists are bounded and sorted newest first; a fixed ``as_of`` makes
paging stable because nothing created later can appear in it.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.ai_analyst.repository import AiRepository, QueryTooLarge
from app.ai_analyst.schemas import LEVELS
from app.ai_analyst.views import (
    AGREEMENT,
    KINDS,
    MAX_HOURS,
    RUN_STATUSES,
    ClassificationQuery,
    ParamError,
    classifications_view,
    commentary_view,
    item_view,
    parse_list,
    runs_view,
    status_view,
)
from app.config import get_settings
from app.database import get_engine
from app.derivatives.api import _error, _resolve_as_of, exact_json
from app.news.analysis import CATEGORIES as NEWS_CATEGORIES

router = APIRouter(prefix="/ai", tags=["ai"])
_AS_OF = Query(description="ISO time with timezone; default now; never in the future")
_Csv = Annotated[str | None, Query(max_length=400, description="comma-separated")]
_Hours = Annotated[int, Query(ge=1, le=MAX_HOURS)]
_Offset = Annotated[int, Query(ge=0, le=10_000)]


def _run(build: Any, not_found: str = "not known at as_of") -> JSONResponse:
    try:
        view = build()
    except ParamError as exc:
        return _error(422, exc.category, str(exc))
    except QueryTooLarge as exc:
        return _error(422, "invalid_parameter", str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"AI analyst tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    if view is None:
        return _error(404, "not_found", not_found)
    return JSONResponse(content=exact_json(view))


def _ready(as_of: datetime | None, engine: Engine | None) -> tuple[datetime | None, JSONResponse | None]:
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return None, err
    if engine is None:
        return None, _error(503, "database_not_configured", "No database is configured.")
    return as_of, None


@router.get("/status")
def ai_status(engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """Configuration, current 24-hour budget use, stored counts and whether credentials are configured (names
    only, never values). No request is made."""
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    return _run(lambda: status_view(AiRepository(engine), get_settings(), now=datetime.now(UTC)))


@router.get("/news/classifications")
def ai_news_classifications(
    engine: Annotated[Engine | None, Depends(get_engine)],
    hours: _Hours = 72,
    category: _Csv = None,
    importance: _Csv = None,
    agreement: _Csv = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: _Offset = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Model classifications of news created in the last ``hours`` before ``as_of``, each next to the Stage 8 rule
    analysis known at ``as_of``. Not a signal."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err

    def build() -> dict[str, Any]:
        q = ClassificationQuery(as_of=as_of, hours=hours, categories=parse_list(category, NEWS_CATEGORIES, "category"),
                                importance=parse_list(importance, LEVELS, "importance"),
                                agreement=parse_list(agreement, AGREEMENT, "agreement"), limit=limit, offset=offset)
        return classifications_view(AiRepository(engine), get_settings(), q)

    return _run(build)


@router.get("/news/items/{item_id}")
def ai_news_item(
    item_id: Annotated[int, Path(ge=1)],
    engine: Annotated[Engine | None, Depends(get_engine)],
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Every model classification of one news item known at ``as_of``."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: item_view(AiRepository(engine), get_settings(), item_id, as_of),
                "no such news item known at as_of")


@router.get("/commentary/{exchange}/{symbol}")
def ai_commentary(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9]{1,30}-[Uu][Ss][Dd][Tt]-[Ss][Ww][Aa][Pp]$")],
    engine: Annotated[Engine | None, Depends(get_engine)],
    history: Annotated[int, Query(ge=1, le=50)] = 10,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """The latest model commentary on one OKX USDT perpetual known at ``as_of`` (with the exact inputs it was
    written from) and the earlier ones. ``latest`` is null when there is none. Not a signal."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: commentary_view(AiRepository(engine), get_settings(), exchange=exchange,
                                        symbol=symbol.upper(), as_of=as_of, history=history))


@router.get("/runs")
def ai_runs(
    engine: Annotated[Engine | None, Depends(get_engine)],
    hours: _Hours = 24,
    kind: _Csv = None,
    status: _Csv = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: _Offset = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Model requests started in the last ``hours`` before ``as_of`` with their outcome, tokens and estimated cost."""
    as_of, err = _ready(as_of, engine)
    if err is not None:
        return err
    return _run(lambda: runs_view(AiRepository(engine), get_settings(), as_of=as_of, hours=hours,
                                  kinds=parse_list(kind, KINDS, "kind"),
                                  statuses=parse_list(status, RUN_STATUSES, "status"), limit=limit, offset=offset))
