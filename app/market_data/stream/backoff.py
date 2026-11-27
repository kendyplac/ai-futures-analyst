"""Exponential backoff with a ceiling and optional jitter."""

import random
from collections.abc import Callable


class Backoff:
    """delay = min(max, base * 2**attempt), plus up to ``jitter`` * delay of random extra."""

    def __init__(
        self,
        base: float,
        maximum: float,
        *,
        jitter: float = 0.2,
        rng: Callable[[], float] = random.random,
    ) -> None:
        if base <= 0 or maximum < base:
            raise ValueError("require 0 < base <= maximum")
        self._base, self._max, self._jitter, self._rng = base, maximum, jitter, rng
        self._attempt = 0

    @property
    def attempt(self) -> int:
        return self._attempt

    def next_delay(self) -> float:
        delay = min(self._max, self._base * (2**self._attempt))
        self._attempt += 1
        if self._jitter:
            delay = min(self._max, delay + delay * self._jitter * self._rng())
        return delay

    def reset(self) -> None:
        self._attempt = 0
