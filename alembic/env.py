"""Alembic environment. Uses the app settings so the URL never lives in a file."""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from app.config import get_settings
from app.database import models  # noqa: F401  (registers tables on Base.metadata)
from app.database.base import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _url() -> str:
    # Tests may inject a URL via -x or config.attributes; otherwise use settings.
    injected = config.attributes.get("sqlalchemy_url")
    if injected:
        return injected
    secret = get_settings().database_url
    if secret is None:
        raise RuntimeError("AFA_DATABASE_URL is not set; cannot run migrations.")
    return secret.get_secret_value()


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
