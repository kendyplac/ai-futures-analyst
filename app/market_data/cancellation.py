"""Cooperative cancellation for blocking (thread-based) work.

Python threads cannot be killed, and an httpx request that is already on the wire cannot be
interrupted safely. Instead a :class:`CancelToken` is installed for the current thread with
:func:`cancellation_scope`; long-running code calls :func:`raise_if_cancelled` at safe points
(before every HTTP attempt, after a response, between processing stages) and sleeps with
:func:`cancellable_sleep`. An in-flight request therefore finishes within its own network
timeout, and nothing new starts after cancellation.

Code that never installs a token (the REST sync CLI, the stream, tests) behaves exactly as before.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_POLL_SECONDS = 0.1


class OperationCancelled(Exception):
    """Raised inside a cancelled operation. Deliberately NOT an ExchangeError (it is not a data failure)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class CancelToken:
    """Thread-safe cancellation flag; a child token is also cancelled when its parent is."""

    def __init__(self, parent: "CancelToken | None" = None) -> None:
        self._event = threading.Event()
        self._parent = parent
        self._reason: str | None = None
        self._lock = threading.Lock()

    def cancel(self, reason: str) -> None:
        with self._lock:
            if self._reason is None:  # the first reason wins
                self._reason = reason
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set() or (self._parent is not None and self._parent.is_cancelled())

    @property
    def reason(self) -> str | None:
        if self._event.is_set():
            return self._reason
        return self._parent.reason if self._parent is not None else None

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled():
            raise OperationCancelled(self.reason or "cancelled")

    def sleep(self, seconds: float) -> None:
        """Sleep up to ``seconds``; raises OperationCancelled as soon as the token is cancelled."""
        end = time.monotonic() + max(seconds, 0.0)
        while True:
            self.raise_if_cancelled()
            left = end - time.monotonic()
            if left <= 0:
                return
            self._event.wait(min(left, _POLL_SECONDS))


_local = threading.local()


def current_token() -> CancelToken | None:
    return getattr(_local, "token", None)


@contextmanager
def cancellation_scope(token: CancelToken) -> Iterator[CancelToken]:
    """Install ``token`` for the current thread (restores the previous one afterwards)."""
    previous = current_token()
    _local.token = token
    try:
        yield token
    finally:
        _local.token = previous


def raise_if_cancelled() -> None:
    token = current_token()
    if token is not None:
        token.raise_if_cancelled()


def cancellable_sleep(seconds: float, fallback: Callable[[float], None] = time.sleep) -> None:
    """Interruptible sleep when a token is installed, ``fallback`` (e.g. an injected fake) otherwise."""
    token = current_token()
    if token is None:
        fallback(seconds)
        return
    if fallback is time.sleep:
        token.sleep(seconds)
    else:  # injected test sleep: keep it, but still honour cancellation around it
        token.raise_if_cancelled()
        fallback(seconds)
        token.raise_if_cancelled()
