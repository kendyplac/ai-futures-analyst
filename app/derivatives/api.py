"""Read-only derivatives API (Stage 7.1: funding). Reads the database only - it never calls an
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
