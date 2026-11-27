"""Single-instance guard: only one process may run the stream for an exchange.

PostgreSQL: a session-level advisory lock held on a dedicated connection, so the
guarantee holds across processes and across API workers. Other databases (SQLite,
used in tests) only get an in-process guard, which is documented as a limitation.
"""

import logging
import zlib

from sqlalchemy import Connection, Engine, text

logger = logging.getLogger(__name__)

_local_locks: set[str] = set()  # in-process fallback for non-PostgreSQL databases


class SingleInstanceLock:
    def __init__(self, engine: Engine, name: str) -> None:
        self._engine = engine
        self._name = name
        self._key = zlib.crc32(name.encode()) & 0x7FFFFFFF
        self._conn: Connection | None = None
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    def try_acquire(self) -> bool:
        if self._held:
            return True
        if self._engine.dialect.name != "postgresql":
            if self._name in _local_locks:
                return False
            _local_locks.add(self._name)
            self._held = True
            return True
        conn = self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")
        try:
            got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": self._key}).scalar())
        except Exception:
            conn.close()
            raise
        if not got:
            conn.close()
            return False
        self._conn, self._held = conn, True
        return True

    def still_held(self) -> bool:
        """Verify the lock connection is alive (a dropped session releases the lock)."""
        if not self._held:
            return False
        if self._conn is None:
            return True
        try:
            self._conn.execute(text("SELECT 1"))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("Single-instance lock connection lost: %s", type(exc).__name__)
            self._held = False
            return False

    def release(self) -> None:
        if not self._held and self._conn is None:
            return
        try:
            if self._conn is not None:
                try:
                    self._conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": self._key})
                finally:
                    self._conn.close()
            else:
                _local_locks.discard(self._name)
        except Exception as exc:  # noqa: BLE001 - release must never raise
            logger.warning("Releasing the stream lock failed: %s", type(exc).__name__)
        finally:
            self._conn, self._held = None, False
