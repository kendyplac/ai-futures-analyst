"""Read-only news API (Stage 8). Reads the database only - it never fetches a source.

Conventions are the derivatives API's (``_error`` envelope, exact JSON, ``as_of`` with a timezone and never in
the future, 503 without a database). Lists are bounded (``limit`` <= 200, ``offset`` <= 10000) and sorted
deterministically; a fixed ``as_of`` makes paging stable because nothing seen later can appear in it.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.database import get_engine
from app.derivatives.api import _error, _resolve_as_of, exact_json
from app.news.analysis import CATEGORIES, DIRECTIONS
from app.news.repository import NewsRepository, QueryTooLarge
from app.news.sources import SOURCES
from app.news.views import (
    MAX_HOURS,
    ParamError,
    instrument_summary_view,
    item_view,
    items_view,
    market_summary_view,
    parse_currency,
    parse_instrument,
    parse_list,
    sources_view,
    window_start,
)
from app.news.views import (
    Query as NewsQuery,
)

router = APIRouter(prefix="/news", tags=["news"])
_AS_OF = Query(description="ISO time with timezone; default now; never in the future")
_SYMBOL_PATH = Path(pattern=r"^[A-Za-z0-9-]{2,40}$")


def _run(build: Any) -> JSONResponse:
    try:
        view = build()
    except ParamError as exc:
        return _error(422, exc.category, str(exc))
    except QueryTooLarge as exc:
        return _error(422, "invalid_parameter", str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"news tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    if view is None:
        return _error(404, "not_found", "no such news item known at as_of")
    return JSONResponse(content=exact_json(view))


def _query(as_of: datetime, *, currency: str | None, include_market_wide: bool, hours: int, start: datetime | None,
           category: str | None, direction: str | None, source: str | None, min_relevance: int, min_impact: int,
           min_confidence: int, sort: str, limit: int, offset: int) -> NewsQuery:
    return NewsQuery(as_of=as_of, start=window_start(as_of, hours, start), currency=currency,
                     include_market_wide=include_market_wide,
                     categories=parse_list(category, CATEGORIES, "category"),
                     directions=parse_list(direction, DIRECTIONS, "direction"),
                     sources=parse_list(source, list(SOURCES), "source"), min_relevance=min_relevance,
                     min_impact=min_impact, min_confidence=min_confidence, sort=sort, limit=limit, offset=offset)


_Hours = Annotated[int, Query(ge=1, le=MAX_HOURS, description="window length when start is not given")]
_Start = Annotated[datetime | None, Query(description="window start (ISO with timezone); overrides hours; <= 90 days")]
_Csv = Annotated[str | None, Query(max_length=400, description="comma-separated")]
_Score = Annotated[int, Query(ge=0, le=100)]
_Limit = Annotated[int, Query(ge=1, le=200)]
_Offset = Annotated[int, Query(ge=0, le=10_000)]


@router.get("/items")
def news_items(
    engine: Annotated[Engine | None, Depends(get_engine)],
    symbol: Annotated[str | None, Query(max_length=40, description="currency (BTC) or OKX instrument")] = None,
    include_market_wide: bool = True,
    hours: _Hours = 24,
    start: _Start = None,
    category: _Csv = None,
    direction: _Csv = None,
    source: _Csv = None,
    min_relevance: _Score = 0,
    min_impact: _Score = 0,
    min_confidence: _Score = 0,
    sort: Literal["newest", "attention"] = "newest",
    limit: _Limit = 50,
    offset: _Offset = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Latest news known at ``as_of``, filtered and scored. Not a signal."""
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return err
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")

    def build() -> dict[str, Any]:
        q = _query(as_of, currency=parse_currency(symbol), include_market_wide=include_market_wide, hours=hours,
                   start=start, category=category, direction=direction, source=source, min_relevance=min_relevance,
                   min_impact=min_impact, min_confidence=min_confidence, sort=sort, limit=limit, offset=offset)
        return items_view(NewsRepository(engine), get_settings(), q)

    return _run(build)


@router.get("/items/{item_id}")
def news_item(
    item_id: Annotated[int, Path(ge=1)],
    engine: Annotated[Engine | None, Depends(get_engine)],
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """One item as known at ``as_of``: its visible revisions and the other items of its story."""
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return err
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    return _run(lambda: item_view(NewsRepository(engine), get_settings(), item_id, as_of))


@router.get("/instrument/{exchange}/{symbol}")
def news_instrument(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, _SYMBOL_PATH],
    engine: Annotated[Engine | None, Depends(get_engine)],
    include_market_wide: bool = True,
    hours: _Hours = 24,
    start: _Start = None,
    category: _Csv = None,
    direction: _Csv = None,
    source: _Csv = None,
    min_relevance: _Score = 0,
    min_impact: _Score = 0,
    min_confidence: _Score = 0,
    sort: Literal["newest", "attention"] = "newest",
    limit: _Limit = 50,
    offset: _Offset = 0,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """News for one OKX USDT perpetual (its base currency named, or market-wide items) as known at ``as_of``."""
    try:
        currency = parse_instrument(symbol)
    except ParamError as exc:
        return _error(422, exc.category, str(exc))
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return err
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")

    def build() -> dict[str, Any]:
        q = _query(as_of, currency=currency, include_market_wide=include_market_wide, hours=hours, start=start,
                   category=category, direction=direction, source=source, min_relevance=min_relevance,
                   min_impact=min_impact, min_confidence=min_confidence, sort=sort, limit=limit, offset=offset)
        return {"exchange": exchange, "symbol": symbol.upper(), **items_view(NewsRepository(engine), get_settings(), q)}

    return _run(build)


@router.get("/instrument/{exchange}/{symbol}/summary")
def news_instrument_summary(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, _SYMBOL_PATH],
    engine: Annotated[Engine | None, Depends(get_engine)],
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """News intelligence of one instrument over 1h / 4h / 24h at ``as_of`` - the same as_of rules as
    ``/derivatives/overview``, so both can be requested for one instant. Independent of it."""
    try:
        currency = parse_instrument(symbol)
    except ParamError as exc:
        return _error(422, exc.category, str(exc))
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return err
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    return _run(lambda: instrument_summary_view(NewsRepository(engine), get_settings(), exchange=exchange,
                                                symbol=symbol.upper(), currency=currency, as_of=as_of))


@router.get("/summary")
def news_summary(
    engine: Annotated[Engine | None, Depends(get_engine)],
    hours: Annotated[int, Query(ge=1, le=168)] = 24,
    as_of: Annotated[datetime | None, _AS_OF] = None,
) -> Any:
    """Market-wide news summary for the last ``hours`` at ``as_of``."""
    as_of, err = _resolve_as_of(as_of)
    if err is not None:
        return err
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    return _run(lambda: market_summary_view(NewsRepository(engine), get_settings(), as_of=as_of, hours=hours))


@router.get("/sources")
def news_sources(engine: Annotated[Engine | None, Depends(get_engine)]) -> Any:
    """The approved sources with their current collection state and health."""
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    return _run(lambda: sources_view(NewsRepository(engine), get_settings(), now=datetime.now(UTC)))

