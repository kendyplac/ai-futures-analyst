"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI
from sqlalchemy import Engine
from pydantic import BaseModel

from app import __version__
from app.config import get_settings
from app.core.logging import configure_logging
from app.database import check_database, get_engine
from app.market_data.api import get_adapter, router as market_router

logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    app: str
    environment: str
    database: Literal["ok", "unavailable", "not_configured"]


@asynccontextmanager
async def _lifespan(_: FastAPI):
    yield
    if get_adapter.cache_info().currsize:
        get_adapter().close()
        get_adapter.cache_clear()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("Starting application: %s", settings.safe_summary())

    app = FastAPI(title=settings.app_name, version=__version__, lifespan=_lifespan)
    app.include_router(market_router)

    @app.get("/health", response_model=HealthResponse)
    def health(engine: Engine | None = Depends(get_engine)) -> HealthResponse:
        db_status = check_database(engine)
        return HealthResponse(
            status="degraded" if db_status == "unavailable" else "ok",
            version=__version__,
            app=settings.app_name,
            environment=settings.environment,
            database=db_status,
        )

    return app


app = create_app()
