"""Single-instance guard: only one process may run the stream for an exchange.

PostgreSQL: a session-level advisory lock held on a dedicated connection, so the
guarantee holds across processes and across API workers. Other databases (SQLite,
used in tests) only get an in-process guard, which is documented as a limitation.
"""

import logging
import threading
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

    def check(self, timeout: float) -> bool:
        """still_held with a client-side time limit (used by the market scanner).

        The probe runs in a helper thread. If it does not answer within ``timeout`` seconds the
        lock counts as LOST: the connection is abandoned (invalidated - its session ended, never
        returned to the pool - in the background once the probe returns) and never used again, so a later release() cannot block on it. The next
        try_acquire() opens a fresh connection; if the old session is in fact still alive and
        holding the lock, PostgreSQL refuses the new attempt, so abandoning is always safe.
        No server or TCP settings are changed.
        """
        if not self._held:
            return False
        conn = self._conn
        if conn is None:
            return True  # in-process lock (non-PostgreSQL): nothing to probe
        outcome: dict[str, str] = {}

        def probe() -> None:
            try:
                conn.execute(text("SELECT 1"))
                outcome["ok"] = "1"
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = type(exc).__name__

        prober = threading.Thread(target=probe, name=f"lock-check-{self._name}", daemon=True)
        prober.start()
        prober.join(timeout)
        if prober.is_alive():
            logger.error("Single-instance lock check did not answer within %.1fs; treating the lock as lost", timeout)
            self._abandon(conn, prober)
            return False
        if "error" in outcome:
            logger.error("Single-instance lock connection lost: %s", outcome["error"])
            self._held = False
            return False
        return True

    def _abandon(self, conn: Connection, prober: threading.Thread) -> None:
        if self._conn is conn:
            self._conn, self._held = None, False

        def close_later() -> None:
            prober.join()  # a connection is never closed while another thread still uses it
            try:
                # invalidate, not just close: close() would return the DBAPI connection to the pool
                # with its session - and the advisory lock - still alive, and a later checkout could
                # silently re-enter that lock. Invalidating ends the session, which releases the lock.
                conn.invalidate()
                conn.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Closing an abandoned lock connection failed: %s", type(exc).__name__)

        threading.Thread(target=close_later, name=f"lock-close-{self._name}", daemon=True).start()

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
