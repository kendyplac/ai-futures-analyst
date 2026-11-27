"""Engine and session helpers. The database URL is a secret and is never logged."""

import logging
from functools import lru_cache

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

logger = logging.getLogger(__name__)


def build_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True)


@lru_cache
def get_engine() -> Engine | None:
    """Return the shared engine, or None if no database is configured."""
    url = get_settings().database_url
    if url is None:
        return None
    return build_engine(url.get_secret_value())


def get_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def check_database(engine: Engine | None) -> str:
    """Return 'not_configured', 'ok' or 'unavailable'. Never raises, never leaks details."""
    if engine is None:
        return "not_configured"
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - health check must not crash
        # Log only the exception type: messages may contain the connection URL.
        logger.warning("Database health check failed: %s", type(exc).__name__)
        return "unavailable"
    return "ok"
