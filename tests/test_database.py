from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.pool import StaticPool

from app.database import Base, check_database, get_engine, get_session_factory
from app.database.models import SystemEvent
from app.main import app

ROOT = Path(__file__).resolve().parent.parent


def _memory_engine():
    return create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )


def test_check_database_states():
    assert check_database(None) == "not_configured"
    assert check_database(_memory_engine()) == "ok"
    assert check_database(create_engine("sqlite:////nonexistent_dir/x.db")) == "unavailable"


def test_models_roundtrip():
    engine = _memory_engine()
    Base.metadata.create_all(engine)
    factory = get_session_factory(engine)
    with factory() as session:
        session.add(SystemEvent(level="INFO", source="test", message="hello"))
        session.commit()
        row = session.scalars(select(SystemEvent)).one()
        assert row.message == "hello"
        assert row.created_at is not None


def test_migration_matches_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'migr.db'}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.attributes["sqlalchemy_url"] = url
    command.upgrade(cfg, "head")
    insp = inspect(create_engine(url))
    assert set(insp.get_table_names()) >= {"system_events", "alembic_version"}
    assert {c["name"] for c in insp.get_columns("system_events")} == {
        c.name for c in SystemEvent.__table__.columns
    }
    command.downgrade(cfg, "base")
    assert "system_events" not in inspect(create_engine(url)).get_table_names()


def _health_with(engine):
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        return TestClient(app).get("/health").json()
    finally:
        app.dependency_overrides.clear()


def test_health_database_ok():
    body = _health_with(_memory_engine())
    assert body["status"] == "ok" and body["database"] == "ok"


def test_health_database_not_configured():
    body = _health_with(None)
    assert body["status"] == "ok" and body["database"] == "not_configured"


def test_health_database_down_is_degraded_without_leaking_url():
    bad = create_engine("sqlite:////nonexistent_dir/secret-path.db")
    resp = TestClient(app)
    app.dependency_overrides[get_engine] = lambda: bad
    try:
        r = resp.get("/health")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert "secret-path" not in r.text


def test_migrations_match_models_exactly(tmp_path):
    """After `upgrade head` the schema has no differences from the ORM models."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    url = f"sqlite:///{tmp_path / 'consistency.db'}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.attributes["sqlalchemy_url"] = url
    command.upgrade(cfg, "head")
    with create_engine(url).connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []
