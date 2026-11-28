"""Read-only derivatives API (Stage 7.1 funding, 7.2 open interest, 7.3 long/short, 7.4 liquidations). Reads the database only - it never calls an
exchange and never starts a collector. Decimals are returned as strings (exact)."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.database import get_engine
from app.derivatives.funding import funding_view
from app.derivatives.repository import DerivativesRepository

router = APIRouter(prefix="/derivatives", tags=["derivatives"])
_USDT_SWAP = re.compile(r"[A-Z0-9]{1,30}-USDT-SWAP")
_CURRENCY = re.compile(r"[A-Z0-9]{1,20}")


def _error(status: int, category: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"category": category, "message": message}})


def exact_json(data: Any) -> Any:
    return jsonable_encoder(data, custom_encoder={Decimal: lambda d: format(d, "f")})


@router.get("/funding/{exchange}/{symbol}")
def funding(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9-]{2,40}$")],
    kind: Literal["settled", "estimate"] = "settled",
    days: Annotated[int, Query(ge=1, le=1500)] = 7,
    limit: Annotated[int, Query(ge=1, le=2000)] = 200,
    zscore: Annotated[float, Query(gt=0, le=20)] = 3.0,
    engine: Engine | None = Depends(get_engine),
) -> Any:
    """Stored funding rates of one instrument (settled history or observed estimates), descriptive
    statistics and freshness, as known now. Not a signal."""
    symbol = symbol.upper()
    if not _USDT_SWAP.fullmatch(symbol):
        return _error(422, "invalid_symbol", "symbol must be an OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    as_of = datetime.now(UTC)
    try:
        view = funding_view(DerivativesRepository(engine), get_settings(), exchange=exchange, symbol=symbol,
                            kind=kind, as_of=as_of, start=as_of - timedelta(days=days), limit=limit, zscore=zscore)
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"derivatives tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    return JSONResponse(content=exact_json(view))


def oi_series(timeframe: str) -> tuple[str, int]:
    """timeframe -> (source, period_seconds): 'snapshot' = current snapshots, else an OKX bar size."""
    from app.derivatives.open_interest import SOURCE_CURRENT, history_source
    from app.market_data.okx import OkxSwapAdapter

    if timeframe == "snapshot":
        return SOURCE_CURRENT, 0
    if timeframe in OkxSwapAdapter.OI_HISTORY_PERIODS:
        return history_source(timeframe), OkxSwapAdapter.OI_HISTORY_PERIODS[timeframe]
    raise ValueError(f"timeframe must be 'snapshot' or one of {list(OkxSwapAdapter.OI_HISTORY_PERIODS)}")


def parse_units(text: str) -> tuple[str, ...]:
    from app.derivatives.open_interest_analytics import UNITS

    units = tuple(dict.fromkeys(u.strip().lower() for u in text.split(",") if u.strip()))
    if not units or any(u not in UNITS for u in units):
        raise ValueError(f"units must be a comma-separated subset of {list(UNITS)}")
    return units


@router.get("/open-interest/{exchange}/{symbol}")
def open_interest(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9-]{2,40}$")],
    timeframe: Annotated[str, Query(max_length=8, description="'snapshot' or an OKX bar size, e.g. 1H, 1D, 1Dutc")] = "snapshot",
    days: Annotated[int, Query(ge=1, le=1500)] = 7,
    as_of: Annotated[datetime | None, Query(description="ISO time with timezone; default now; never in the future")] = None,
    units: Annotated[str, Query(max_length=40)] = "contracts,coin,usd",
    limit: Annotated[int, Query(ge=1, le=2000)] = 200,
    zscore: Annotated[float, Query(gt=0, le=20)] = 3.0,
    include_provisional: bool = False,
    engine: Engine | None = Depends(get_engine),
) -> Any:
    """Stored open interest of one instrument and one series (snapshots or one bar size) as known at
    ``as_of``: rows, descriptive analytics per unit, freshness. Not a signal."""
    from app.derivatives.open_interest import open_interest_view

    symbol = symbol.upper()
    if not _USDT_SWAP.fullmatch(symbol):
        return _error(422, "invalid_symbol", "symbol must be an OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    try:
        source, period_seconds = oi_series(timeframe)
        unit_list = parse_units(units)
    except ValueError as exc:
        return _error(422, "invalid_parameter", str(exc))
    now = datetime.now(UTC)
    if as_of is None:
        as_of = now
    elif as_of.tzinfo is None:
        return _error(422, "invalid_as_of", "as_of needs a timezone, e.g. 2026-11-28T12:00:00Z")
    elif as_of > now:
        return _error(422, "invalid_as_of", "as_of cannot be in the future")
    as_of = as_of.astimezone(UTC)
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    try:
        view = open_interest_view(DerivativesRepository(engine), get_settings(), exchange=exchange, symbol=symbol,
                                  source=source, period_seconds=period_seconds, as_of=as_of,
                                  start=as_of - timedelta(days=days), limit=limit, units=unit_list, zscore=zscore,
                                  include_provisional=include_provisional)
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"derivatives tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    view["timeframe"] = timeframe
    return JSONResponse(content=exact_json(view))


@router.get("/long-short/{exchange}/{symbol}")
def long_short(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9-]{1,40}$", description="instrument id, or a currency for currency_accounts")],
    dataset: Literal["accounts", "top_accounts", "top_positions", "currency_accounts"] = "accounts",
    scope: Literal["instrument", "currency"] | None = None,
    metric: Literal["accounts", "top_trader_accounts", "top_trader_positions"] | None = None,
    timeframe: Annotated[str, Query(max_length=8, description="OKX bar size, e.g. 5m, 1H, 1D (UTC+8), 1Dutc")] = "1H",
    days: Annotated[int, Query(ge=1, le=1500)] = 7,
    as_of: Annotated[datetime | None, Query(description="ISO time with timezone; default now; never in the future")] = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 200,
    zscore: Annotated[float, Query(gt=0, le=20)] = 3.0,
    include_provisional: bool = False,
    engine: Engine | None = Depends(get_engine),
) -> Any:
    """Stored long/short ratios of ONE series (dataset + bar size) of one instrument or currency as known
    at ``as_of``: rows, descriptive analytics, freshness. ``scope`` / ``metric`` are optional checks that
    must match the dataset (incompatible series are never mixed). Not a signal."""
    from app.derivatives.long_short import DATASETS, long_short_view

    spec = DATASETS[dataset]
    if (scope is not None and scope != spec.scope.value) or (metric is not None and metric != spec.metric.value):
        return _error(422, "incompatible_filters",
                      f"dataset {dataset} is scope={spec.scope.value}, metric={spec.metric.value}")
    symbol = symbol.upper()
    pattern, example = (_CURRENCY, "BTC") if dataset == "currency_accounts" else (_USDT_SWAP, "BTC-USDT-SWAP")
    if not pattern.fullmatch(symbol):
        return _error(422, "invalid_symbol", f"{dataset} needs a symbol like {example}")
    now = datetime.now(UTC)
    if as_of is None:
        as_of = now
    elif as_of.tzinfo is None:
        return _error(422, "invalid_as_of", "as_of needs a timezone, e.g. 2026-11-28T12:00:00Z")
    elif as_of > now:
        return _error(422, "invalid_as_of", "as_of cannot be in the future")
    as_of = as_of.astimezone(UTC)
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    try:
        view = long_short_view(DerivativesRepository(engine), get_settings(), exchange=exchange, symbol=symbol,
                               dataset=dataset, period=timeframe, as_of=as_of, start=as_of - timedelta(days=days),
                               limit=limit, zscore=zscore, include_provisional=include_provisional)
    except ValueError as exc:
        return _error(422, "invalid_parameter", str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"derivatives tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    return JSONResponse(content=exact_json(view))


@router.get("/liquidations/{exchange}/{symbol}")
def liquidations(
    exchange: Annotated[Literal["okx"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9-]{2,40}$")],
    hours: Annotated[int, Query(ge=1, le=720, description="window length when 'start' is not given")] = 24,
    start: Annotated[datetime | None, Query(description="window start (ISO with timezone)")] = None,
    end: Annotated[datetime | None, Query(description="window end (ISO with timezone); capped at as_of")] = None,
    as_of: Annotated[datetime | None, Query(description="ISO time with timezone; default now; never in the future")] = None,
    side: Literal["long", "short"] | None = None,
    bucket_seconds: Annotated[int, Query(ge=60, le=86400)] = 3600,
    limit: Annotated[int, Query(ge=1, le=2000)] = 200,
    engine: Engine | None = Depends(get_engine),
) -> Any:
    """Stored liquidations of one instrument as known at ``as_of``: events, descriptive analytics, the
    stream's coverage and freshness. A SAMPLE of OKX's public stream, not all liquidations. Not a signal."""
    from app.derivatives.liquidations import liquidation_view

    symbol = symbol.upper()
    if not _USDT_SWAP.fullmatch(symbol):
        return _error(422, "invalid_symbol", "symbol must be an OKX USDT perpetual, e.g. BTC-USDT-SWAP")
    now = datetime.now(UTC)
    for name, value in (("as_of", as_of), ("start", start), ("end", end)):
        if value is not None and value.tzinfo is None:
            return _error(422, f"invalid_{name}", f"{name} needs a timezone, e.g. 2026-11-28T12:00:00Z")
    if as_of is None:
        as_of = now
    elif as_of > now:
        return _error(422, "invalid_as_of", "as_of cannot be in the future")
    as_of = as_of.astimezone(UTC)
    end = min(end.astimezone(UTC), as_of) if end is not None else as_of
    start = start.astimezone(UTC) if start is not None else end - timedelta(hours=hours)
    if start >= end:
        return _error(422, "invalid_window", "start must be before end (end is capped at as_of)")
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    try:
        view = liquidation_view(DerivativesRepository(engine), get_settings(), exchange=exchange, symbol=symbol,
                                as_of=as_of, start=start, end=end, limit=limit, bucket_seconds=bucket_seconds, side=side)
    except ValueError as exc:
        return _error(422, "invalid_parameter", str(exc))
    except SQLAlchemyError as exc:
        return _error(503, "database_error", f"derivatives tables unavailable ({type(exc).__name__}); "
                                             "are the migrations applied (alembic upgrade head)?")
    return JSONResponse(content=exact_json(view))
