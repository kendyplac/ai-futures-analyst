"""Read-only market-data endpoints.

``/market/candles`` reads ONLY from the database. ``/market/status`` and
``/market/symbols`` query the exchange live and report failures explicitly.
Error bodies contain a fixed message per failure category, never raw exception
text, URLs or traces.
"""

from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import Engine

from app.config import get_settings
from app.database import get_engine
from app.market_data.errors import ExchangeError
from app.market_data.exchange import ExchangeAdapter, create_adapter
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.market_data.universe import select_universe

router = APIRouter(prefix="/market", tags=["market"])


ExchangeName = Literal["binance_usdm", "okx"]


@lru_cache
def get_adapter_for(name: str) -> ExchangeAdapter:
    return create_adapter(get_settings(), name)


def resolve_exchange(
    exchange: Annotated[
        ExchangeName | None,
        Query(description="Exchange to use; defaults to AFA_MARKET_EXCHANGE."),
    ] = None,
) -> str:
    return exchange or get_settings().market_exchange


def get_adapter(exchange: str = Depends(resolve_exchange)) -> ExchangeAdapter:
    return get_adapter_for(exchange)


def close_adapters() -> None:
    if get_adapter_for.cache_info().currsize:
        for name in ("binance_usdm", "okx"):
            try:
                get_adapter_for(name).close()
            except Exception:  # noqa: BLE001 - shutdown must not fail
                pass
        get_adapter_for.cache_clear()


class ErrorBody(BaseModel):
    category: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody


def _error(status_code: int, category: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content={"error": {"category": category, "message": message}}
    )


def _exchange_error(exc: ExchangeError) -> JSONResponse:
    return _error(503, exc.category.value, exc.public_message)


class StatusResponse(BaseModel):
    exchange: str
    status: Literal["ok", "unavailable"]
    failure_category: str | None
    server_time: datetime | None
    clock_skew_ms: int | None
    latency_ms: int | None
    data_source: str


@router.get("/status", response_model=StatusResponse)
def market_status(adapter: ExchangeAdapter = Depends(get_adapter)) -> StatusResponse:
    """Live exchange connectivity check (HTTP 200 even when the exchange is unreachable)."""
    report = adapter.check_connectivity()
    return StatusResponse(
        exchange=report.exchange,
        status="ok" if report.ok else "unavailable",
        failure_category=report.failure_category.value if report.failure_category else None,
        server_time=report.server_time,
        clock_skew_ms=report.clock_skew_ms,
        latency_ms=report.latency_ms,
        data_source=adapter.source,
    )


class SymbolsResponse(BaseModel):
    exchange: str
    requested: int
    selected: list[str]
    unavailable: dict[str, str]


@router.get("/symbols", response_model=SymbolsResponse, responses={503: {"model": ErrorResponse}})
def market_symbols(
    adapter: ExchangeAdapter = Depends(get_adapter), exchange: str = Depends(resolve_exchange)
):
    """Configured symbols checked against the exchange's real contract listing."""
    requested = get_settings().symbols_for(exchange)
    try:
        contracts = adapter.list_contracts()
    except ExchangeError as exc:
        return _exchange_error(exc)
    universe = select_universe(contracts, requested)
    return SymbolsResponse(
        exchange=adapter.name,
        requested=len(requested),
        selected=universe.selected,
        unavailable=universe.unavailable,
    )


def _fmt(value: Decimal) -> str:
    """Plain decimal string without the padding zeros of NUMERIC(30,10)."""
    return format(value.normalize(), "f")


class CandleOut(BaseModel):
    open_time: datetime
    close_time: datetime
    # Decimals are serialized as strings to avoid float precision loss.
    open: str
    high: str
    low: str
    close: str
    volume: str
    quote_volume: str | None
    trade_count: int | None
    is_final: bool
    source: str


class CandlesResponse(BaseModel):
    exchange: str
    symbol: str
    timeframe: str
    count: int
    candles: list[CandleOut]


@router.get("/candles", response_model=CandlesResponse, responses={503: {"model": ErrorResponse}})
def market_candles(
    symbol: Annotated[str, Query(pattern=r"^[A-Za-z0-9-]{2,40}$")],
    timeframe: Timeframe,
    limit: Annotated[int, Query(ge=1, le=1500)] = 100,
    include_provisional: bool = False,
    exchange: str = Depends(resolve_exchange),
    engine: Engine | None = Depends(get_engine),
):
    """Stored candles (oldest first). Read from the database, never from the exchange."""
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    rows = CandleRepository(engine).get_candles(
        exchange,
        symbol.upper(),
        timeframe,
        limit=limit,
        include_provisional=include_provisional,
    )
    return CandlesResponse(
        exchange=exchange,
        symbol=symbol.upper(),
        timeframe=timeframe.value,
        count=len(rows),
        candles=[
            CandleOut(
                open_time=r.open_time,
                close_time=r.close_time,
                open=_fmt(r.open),
                high=_fmt(r.high),
                low=_fmt(r.low),
                close=_fmt(r.close),
                volume=_fmt(r.volume),
                quote_volume=_fmt(r.quote_volume) if r.quote_volume is not None else None,
                trade_count=r.trade_count,
                is_final=r.is_final,
                source=r.source,
            )
            for r in rows
        ],
    )
