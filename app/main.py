"""FastAPI application entry point."""

import asyncio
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
from app.market_data.api import close_adapters, router as market_router
from app.market_data.stream.api import router as stream_router
from app.technical_analysis.api import router as analysis_router
from app.scanner.api import router as scanner_router
from app.derivatives.api import router as derivatives_router
from app.news.api import router as news_router
from app.macro.api import router as macro_router
from app.ai_analyst.api import router as ai_router
from app.signals.api import router as signals_router
from app.risk.api import router as risk_router
from app.backtesting.api import router as backtests_router
from app.research.api import router as research_router
from app.paper_trading.api import router as paper_router

logger = logging.getLogger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    version: str
    app: str
    environment: str
    database: Literal["ok", "unavailable", "not_configured"]


def create_embedded_stream(settings, engine):
    """Factory for the embedded stream (replaceable in tests)."""
    from app.market_data.stream.service import create_stream_service

    return create_stream_service(settings, engine)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    settings, task, service = get_settings(), None, None
    engine = get_engine()
    if settings.stream_enabled and settings.stream_embedded:
        if engine is None:
            logger.error("AFA_STREAM_EMBEDDED needs AFA_DATABASE_URL; stream not started")
        else:
            # Every worker tries; the single-instance lock keeps exactly one connected.
            service = create_embedded_stream(settings, engine)
            task = asyncio.create_task(service.run(), name="embedded-stream")
    scan_loop = None
    if settings.scanner_enabled and engine is not None:
        scan_loop = asyncio.create_task(_periodic_scans(settings), name="periodic-scanner")
    try:
        yield
    finally:
        if scan_loop is not None:
            scan_loop.cancel()
            await asyncio.gather(scan_loop, return_exceptions=True)
        if service is not None and task is not None:
            service.request_stop()
            try:
                await asyncio.wait_for(task, timeout=20)
            except Exception:  # noqa: BLE001 - shutdown must not raise
                task.cancel()
            if hasattr(service, "close"):
                service.close()
        close_adapters()


async def _periodic_scans(settings) -> None:
    """AFA_SCANNER_ENABLED: one scan every AFA_SCANNER_INTERVAL_SECONDS (skipped while one runs)."""
    from app.scanner.api import get_scanner
    from app.scanner.service import ScanBusyError, scan_params

    while True:
        scanner = get_scanner()
        if scanner is not None:
            try:
                await scanner.start(scan_params(settings), manual=False)
                # on shutdown (cancel): stop the scan cooperatively and wait for its cleanup
                await scanner.wait(stop_on_cancel=True)
            except ScanBusyError:
                pass
            except Exception:  # noqa: BLE001 - never kill the app
                logger.exception("Periodic scan failed to start")
        await asyncio.sleep(settings.scanner_interval_seconds)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("Starting application: %s", settings.safe_summary())

    app = FastAPI(title=settings.app_name, version=__version__, lifespan=_lifespan)
    app.include_router(market_router)
    app.include_router(stream_router)
    app.include_router(analysis_router)
    app.include_router(scanner_router)
    app.include_router(derivatives_router)
    app.include_router(news_router)
    app.include_router(macro_router)
    app.include_router(ai_router)
    app.include_router(signals_router)
    app.include_router(risk_router)
    app.include_router(backtests_router)
    app.include_router(research_router)
    app.include_router(paper_router)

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
