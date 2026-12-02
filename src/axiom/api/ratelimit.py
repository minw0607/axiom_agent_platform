"""Per-key rate limits (threat model T-09, unbounded consumption).

Each authenticated key has two token buckets: one for writes (submissions and reviews, which
start model work) and one for reads (polling, lists, evidence). A bucket holds up to a
minute's allowance and refills evenly, so a client may burst and then settles to the rate.
A request over the limit gets 429 rate-limited with Retry-After.

Buckets are counted after the key is authenticated, so only configured keys ever get one
and a flood of made-up keys cannot grow memory. The count is per API process: with several
API replicas, each enforces its own allowance (ADR 0018).
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from axiom.settings import Settings

Clock = Callable[[], float]
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class RateLimiter:
    """Token buckets keyed by principal. `take` returns None when allowed, otherwise the
    seconds until the next token."""

    def __init__(self, per_minute: int, clock: Clock = time.monotonic) -> None:
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        self.capacity = float(per_minute)
        self.per_second = per_minute / 60
        self.clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}
        # Sync dependencies run in a thread pool, so two requests can take at once.
        self._lock = threading.Lock()

    def take(self, key: str) -> float | None:
        with self._lock:
            now = self.clock()
            tokens, last = self._buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.per_second)
            if tokens >= 1:
                self._buckets[key] = (tokens - 1, now)
                return None
            self._buckets[key] = (tokens, now)
            return (1 - tokens) / self.per_second


@dataclass(frozen=True)
class RateLimits:
    writes: RateLimiter | None
    reads: RateLimiter | None

    @classmethod
    def from_settings(cls, settings: Settings, clock: Clock = time.monotonic) -> RateLimits:
        def limiter(per_minute: int | None) -> RateLimiter | None:
            return None if per_minute is None else RateLimiter(per_minute, clock)

        return cls(limiter(settings.rate_limit_writes), limiter(settings.rate_limit_reads))

    def check(self, method: str, key: str) -> int | None:
        """None when allowed; otherwise whole seconds for Retry-After."""
        limiter = self.reads if method.upper() in READ_METHODS else self.writes
        if limiter is None:
            return None
        wait = limiter.take(key)
        return None if wait is None else max(1, math.ceil(wait))
