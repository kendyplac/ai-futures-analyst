import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.database import models  # noqa: F401


@pytest.fixture(params=["sqlite", "postgres"])
def engine(request):
    """SQLite always; PostgreSQL too when AFA_TEST_DATABASE_URL is set (CI sets it)."""
    if request.param == "sqlite":
        eng = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    else:
        url = os.environ.get("AFA_TEST_DATABASE_URL")
        if not url:
            pytest.skip("AFA_TEST_DATABASE_URL not set")
        eng = create_engine(url)
        Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def stream_engine(request, tmp_path):
    """Engine safe for the multi-threaded stream service (file SQLite / real PostgreSQL)."""
    if request.param == "sqlite":
        eng = create_engine(f"sqlite:///{tmp_path / 'stream.db'}")
    else:
        url = os.environ.get("AFA_TEST_DATABASE_URL")
        if not url:
            pytest.skip("AFA_TEST_DATABASE_URL not set")
        eng = create_engine(url)
        Base.metadata.drop_all(eng)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()
