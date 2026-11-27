"""Client-side request-weight limiter (sliding 60 s window)."""

import threading
import time
from collections import deque
from collections.abc import Callable


class WeightRateLimiter:
    """Blocks until a request of a given weight fits in the per-minute budget.

    Clock and sleep are injectable so tests run instantly and deterministically.
    Thread-safe: several worker threads may share one limiter (e.g. the market scanner);
    the reservation is atomic and waiting happens outside the lock.
    """

    def __init__(
        self,
        weight_per_minute: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        window_seconds: float = 60.0,
    ) -> None:
        self._budget = weight_per_minute
        self._clock = clock
        self._sleep = sleep
        self._window = window_seconds
        self._events: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= self._window:
            self._events.popleft()

    def acquire(self, weight: int) -> float:
        """Reserve ``weight``; returns the number of seconds waited."""
        weight = min(weight, self._budget)  # a single request can never exceed the budget
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                used = sum(w for _, w in self._events)
                if used + weight <= self._budget:
                    self._events.append((now, weight))
                    return waited
                delay = max(self._window - (now - self._events[0][0]), 0.001)
            self._sleep(delay)
            waited += delay
