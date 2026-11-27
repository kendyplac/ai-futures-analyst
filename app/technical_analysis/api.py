"""GET /analysis/{exchange}/{symbol} - descriptive analysis of stored candles (read-only)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import Engine

from app.database import get_engine
from app.market_data.repository import CandleRepository
from app.market_data.timeframes import Timeframe
from app.technical_analysis.engine import DEFAULT_CANDLES, AnalysisEngine

router = APIRouter(prefix="/analysis", tags=["analysis"])

DEFAULT_TIMEFRAMES = "1h,4h,1d"


def _error(status: int, category: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"category": category, "message": message}})


@router.get("/{exchange}/{symbol}")
def analysis(
    exchange: Annotated[Literal["binance_usdm", "okx"], Path()],
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9-]{2,40}$")],
    timeframes: Annotated[str, Query(description="Comma-separated: 1m,5m,15m,1h,4h,1d")] = DEFAULT_TIMEFRAMES,
    candles: Annotated[int, Query(ge=30, le=1500, description="Most recent closed candles per timeframe (1000 lets every indicator converge)")] = DEFAULT_CANDLES,
    include_provisional: bool = False,
    engine: Engine | None = Depends(get_engine),
) -> Any:
    """Indicators, trend/volatility/volume states, market structure and multi-timeframe comparison
    computed from candles already stored in the database. Never calls the exchange. Not a signal."""
    names = [t.strip() for t in timeframes.split(",") if t.strip()]
    allowed = {tf.value for tf in Timeframe}
    bad = [t for t in names if t not in allowed]
    if not names or bad or len(set(names)) != len(names):
        return _error(422, "invalid_timeframes",
                      f"timeframes must be a non-empty, unique, comma-separated subset of {sorted(allowed)}")
    if engine is None:
        return _error(503, "database_not_configured", "No database is configured.")
    result = AnalysisEngine(CandleRepository(engine)).analyze(
        exchange, symbol.upper(), [Timeframe(t) for t in names],
        candles=candles, include_provisional=include_provisional,
    )
    return JSONResponse(content=jsonable_encoder(result))
