"""Exponential backoff helper for reconnect logic."""
from __future__ import annotations

import random

from app.config import settings


class Backoff:
    """Tracks current delay; bumps it on each failure, resets on success."""

    def __init__(self,
                 initial: int | None = None,
                 maximum: int | None = None,
                 factor: float = 2.0):
        self.initial = initial or settings.wan_reconnect_initial_delay_seconds
        self.maximum = maximum or settings.wan_reconnect_max_delay_seconds
        self.factor  = factor
        self.current = self.initial
        self.failures = 0

    def fail(self) -> float:
        """Record a failure and spread retries within the configured ceiling."""
        self.failures += 1
        delay = min(self.current, self.maximum)
        self.current = min(self.maximum, max(self.initial, int(self.current * self.factor)))
        if delay == self.maximum:
            # At the ceiling, spread the preceding two seconds. Adding
            # jitter and then clamping would make every retry coincide.
            lower = min(delay, max(self.initial, delay - 2))
            return random.uniform(lower, delay)
        return random.uniform(delay, min(self.maximum, delay + 2))

    def succeed(self) -> None:
        self.failures = 0
        self.current  = self.initial
