"""Retry back-off policy: capped exponential back-off with "equal jitter".

Why jitter: if a dependency fails and 1,000 jobs fail together, a plain exponential schedule
retries them all at the same instant (a "thundering herd") and knocks the dependency over
again. Equal jitter keeps half of the exponential delay as a guaranteed minimum and spreads
the other half randomly.
"""

import random
from collections.abc import Callable
from dataclasses import dataclass

_MAX_EXPONENT = 30  # avoids float overflow for absurd attempt numbers


@dataclass(frozen=True)
class RetryPolicy:
    base_seconds: float = 1.0
    max_seconds: float = 300.0
    jitter: bool = True

    def __post_init__(self) -> None:
        if self.base_seconds <= 0 or self.max_seconds < self.base_seconds:
            raise ValueError("require 0 < base_seconds <= max_seconds")

    def delay_seconds(
        self, attempt_number: int, rng: Callable[[], float] = random.random
    ) -> float:
        """Delay before the retry that follows failed attempt ``attempt_number`` (1-based)."""
        if attempt_number < 1:
            raise ValueError("attempt_number is 1-based")
        exponent = min(attempt_number - 1, _MAX_EXPONENT)
        ceiling = min(self.max_seconds, self.base_seconds * (2**exponent))
        if not self.jitter:
            return ceiling
        return ceiling / 2 + rng() * ceiling / 2
