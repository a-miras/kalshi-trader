"""Token bucket and backoff, with a fake clock (no real waiting)."""

import asyncio
import random

import pytest

from kalshi_client.rate_limit import BASIC_TIER, Backoff, TokenBucket


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_bucket_allows_burst_then_waits_at_refill_rate() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate=100, clock=clock, sleep=clock.sleep)  # Basic write budget

    async def scenario() -> None:
        for _ in range(10):  # 10 orders x 10 tokens = the full bucket, no waiting
            assert await bucket.acquire(10) == 0
        waited = await bucket.acquire(10)  # 11th order waits for 10 tokens at 100/s
        assert waited == pytest.approx(0.1)

    asyncio.run(scenario())
    assert clock.now == pytest.approx(0.1)


def test_sustained_rate_matches_budget_over_cost() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate=BASIC_TIER.read_per_second, clock=clock, sleep=clock.sleep)

    async def scenario() -> None:
        for _ in range(20 + 200):  # burst of 20, then 200 more at 20/s
            await bucket.acquire(10)

    asyncio.run(scenario())
    assert clock.now == pytest.approx(10.0, rel=1e-6)


def test_light_requests_cost_less() -> None:
    clock = FakeClock()
    bucket = TokenBucket(rate=100, clock=clock, sleep=clock.sleep)

    async def scenario() -> None:
        for _ in range(50):  # 50 cancels x 2 tokens fit in the bucket
            await bucket.acquire(2)

    asyncio.run(scenario())
    assert clock.now == 0


def test_invalid_bucket_arguments() -> None:
    with pytest.raises(ValueError):
        TokenBucket(rate=0)
    bucket = TokenBucket(rate=10)
    with pytest.raises(ValueError, match="exceeds"):
        asyncio.run(bucket.acquire(11))


def test_backoff_grows_exponentially_with_jitter_and_cap() -> None:
    backoff = Backoff(base=0.5, cap=8.0)
    rng = random.Random(1)
    for attempt, ceiling in enumerate([0.5, 1.0, 2.0, 4.0, 8.0, 8.0]):
        delay = backoff.delay(attempt, rng)
        assert ceiling * 0.5 <= delay <= ceiling
    with pytest.raises(ValueError):
        backoff.delay(-1)
