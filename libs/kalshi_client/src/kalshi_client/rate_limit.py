"""Client-side rate limiting and retry backoff.

Kalshi meters requests with token buckets: a per-second budget of tokens for
reads and another for writes, and each request costs tokens (10 by default;
cancel and get-order cost 2). The client waits for tokens before sending so it
stays under the limit, and backs off exponentially if Kalshi still answers 429.

Times here are seconds as floats; they are durations, not money.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

__all__ = ["BASIC_TIER", "Backoff", "TierLimits", "TokenBucket"]

Sleep = Callable[[float], Awaitable[None]]
_EPSILON = 1e-9


@dataclass(frozen=True, slots=True)
class TierLimits:
    """Per-second token budgets for one Kalshi API tier."""

    read_per_second: float
    write_per_second: float
    balance_per_second: float = 1.0


BASIC_TIER = TierLimits(read_per_second=200, write_per_second=100, balance_per_second=1)
"""Kalshi's default tier (docs: Basic, 200 read / 100 write tokens per second)."""


class TokenBucket:
    """A bucket that refills continuously at ``rate`` tokens per second.

    ``acquire(cost)`` waits until ``cost`` tokens are available, then takes them.
    The clock and sleep are injectable so tests run instantly.
    """

    def __init__(
        self,
        rate: float,
        capacity: float | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self.rate = rate
        self.capacity = capacity if capacity is not None else rate
        if self.capacity <= 0:
            raise ValueError("capacity must be positive")
        self._tokens = self.capacity
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
        self._updated = now

    @property
    def available(self) -> float:
        self._refill()
        return self._tokens

    async def acquire(self, cost: float) -> float:
        """Take ``cost`` tokens, waiting if needed. Returns seconds waited."""
        if cost <= 0:
            raise ValueError("cost must be positive")
        if cost > self.capacity:
            raise ValueError(f"cost {cost} exceeds bucket capacity {self.capacity}")
        waited = 0.0
        async with self._lock:
            while True:
                self._refill()
                # Tolerance: after waiting exactly long enough, float rounding can leave
                # the bucket a hair short, which would otherwise loop on ~0 s waits.
                if self._tokens >= cost - _EPSILON:
                    self._tokens = max(0.0, self._tokens - cost)
                    return waited
                delay = (cost - self._tokens) / self.rate
                waited += delay
                await self._sleep(delay)


@dataclass(frozen=True, slots=True)
class Backoff:
    """Exponential backoff with jitter: ``base * 2**attempt``, capped, times U(0.5, 1)."""

    base: float = 0.5
    cap: float = 8.0

    def delay(self, attempt: int, rng: random.Random | None = None) -> float:
        """Seconds to wait before retry number ``attempt`` (0-based)."""
        if attempt < 0:
            raise ValueError("attempt must be non-negative")
        ceiling = min(self.cap, self.base * (2.0**attempt))
        jitter: float = (rng or random).uniform(0.5, 1.0)
        return ceiling * jitter
