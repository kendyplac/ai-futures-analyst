"""Read-only stream endpoints. Control (start/stop) is deliberately NOT exposed over HTTP:
the app has no authentication yet, so the stream is started/stopped by the process
supervisor, the CLI, or the embedded-mode setting."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy import Engine

from app.config import get_settings
from app.database import get_engine
from app.market_data.stream.view import stream_latest, stream_status

router = APIRouter(prefix="/market/stream", tags=["stream"])

StreamExchange = Annotated[Literal["okx"], Query(description="Only OKX streaming is implemented.")]


def _no_db() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error": {"category": "database_not_configured", "message": "No database is configured."}},
    )


@router.get("/status")
def status(exchange: StreamExchange = "okx", engine: Engine | None = Depends(get_engine)) -> Any:
    """Connection health, subscriptions, freshness, reconnects, recovery state."""
    if engine is None:
        return _no_db()
    return stream_status(engine, get_settings(), exchange)


@router.get("/latest")
def latest(
    exchange: StreamExchange = "okx",
    symbol: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9-]{2,40}$")] = None,
    engine: Engine | None = Depends(get_engine),
) -> Any:
    """Latest tickers and still-forming candles, each with its age in seconds."""
    if engine is None:
        return _no_db()
    return stream_latest(engine, get_settings(), exchange, symbol.upper() if symbol else None)
