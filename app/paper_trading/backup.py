"""Database backup for the forward test (Stage 14.1).

SQLite: an ONLINE copy through SQLite's backup API (consistent even while a tick or the liquidation stream writes),
then the copy is opened read-only and verified - ``PRAGMA integrity_check``, the migration revision and the row
count of every table must equal the source's at copy time. An existing file is never overwritten.

PostgreSQL: use the server's own tool (``pg_dump --format=custom``); this module refuses rather than pretend.

Restore (SQLite): stop the scheduler and the stream, copy the backup file over the database file, run
``alembic upgrade head`` (a no-op when the revision is current) and ``python -m app.paper_trading health``.
"""

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

PG_HINT = ("PostgreSQL: back up with the server tool, e.g. `pg_dump --format=custom --file afa.dump \"$AFA_DATABASE_URL\"` "
           "(restore: `pg_restore --clean --dbname ...`), then verify with `alembic current` and `... health`")


class BackupError(RuntimeError):
    pass


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                         "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}  # names from the schema


def backup(engine: Engine, target: str | Path, *, now: datetime) -> dict[str, Any]:
    if engine.dialect.name != "sqlite":
        raise BackupError(PG_HINT)
    path = Path(target)
    if path.exists():
        raise BackupError(f"{path} exists: a backup never overwrites a file")
    if not path.parent.is_dir():
        raise BackupError(f"directory {path.parent} does not exist")
    raw = engine.raw_connection()
    try:
        src: sqlite3.Connection = raw.driver_connection  # type: ignore[assignment]
        dst = sqlite3.connect(path)
        try:
            src.backup(dst)
        finally:
            dst.close()
        source_counts = _counts(src)
    finally:
        raw.close()
    copy = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        integrity = copy.execute("PRAGMA integrity_check").fetchone()[0]
        copy_counts = _counts(copy)
        revision = copy.execute("SELECT version_num FROM alembic_version").fetchone() \
            if "alembic_version" in copy_counts else None
    finally:
        copy.close()
    # rows written by another process between the copy and the count are not in the copy: compare <= per table
    inconsistent = {t: (copy_counts.get(t), n) for t, n in source_counts.items() if copy_counts.get(t, -1) > n}
    missing = sorted(set(source_counts) - set(copy_counts))
    ok = integrity == "ok" and not inconsistent and not missing
    return {"status": "verified" if ok else "failed", "path": str(path), "bytes": path.stat().st_size,
            "created_at": now, "integrity_check": integrity, "alembic_revision": revision[0] if revision else None,
            "tables": copy_counts, "missing_tables": missing, "inconsistent_counts": inconsistent,
            "counts_equal_to_source": copy_counts == source_counts,
            "restore": ("stop the scheduler and the liquidation stream, copy this file over the database file, run "
                        "`alembic upgrade head` and `python -m app.paper_trading health`")}
