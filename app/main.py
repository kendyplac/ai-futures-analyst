"""FastAPI application entry point."""

import logging
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel

from app import __version__
from app.config import get_settings
from app.core.logging import configure_logging

logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str
    app: str
    environment: str


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("Starting application: %s", settings.safe_summary())

    app = FastAPI(title=settings.app_name, version=__version__)

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            app=settings.app_name,
            environment=settings.environment,
        )

    return app


app = create_app()
