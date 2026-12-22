"""The strategy service on a real Redis and database."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from common.bus import RedisPublisher, decode_entry
from common.enums import Mode, Source, Stream
from common.events import Book, Envelope, Heartbeat, new_envelope
from strategy.config import load_strategy_settings
from strategy.runner import StrategyRunner
from strategy.service import StrategyService
from tests.strategy.conftest import B, World

pytestmark = pytest.mark.integration


async def entries(redis: Redis, stream: Stream) -> list[Envelope[Any]]:
    found: Any = await redis.xrange(stream.value)
    return [decode_entry(fields) for _, fields in found or []]


async def until(check: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(15):
        while not await check():
            await asyncio.sleep(0.02)


def scenario(
    world: World, url: str, body: Callable[[Redis, StrategyService], Awaitable[None]]
) -> None:
    async def run(runner: StrategyRunner) -> None:
        redis = Redis.from_url(url)
        config = load_strategy_settings(env_file=None).model_copy(update={"refresh_interval": 0.05})
        service = StrategyService(
            runner=runner, redis=redis, publisher=RedisPublisher(redis), config=config
        )
        try:
            await body(redis, service)
        finally:
            await redis.aclose()

    world.with_runner(run)


def envelope(world: World, book: Book, mode: Mode | None = None) -> Envelope[Book]:
    return new_envelope(book, source=Source.INGESTER, mode=mode or world.mode, ts=world.now)


def test_books_and_predictions_become_intents(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: StrategyService) -> None:
        bus = RedisPublisher(redis)
        await bus.publish(envelope(world, world.book()))  # before the start: not read
        task = asyncio.create_task(service.run())
        try:

            async def started() -> bool:
                return bool(service._positions)

            await until(started)
            await redis.xadd(Stream.MD_BOOKS.value, {"event": "not json"})
            await bus.publish(envelope(world, world.book(market=B), Mode.LIVE))
            await bus.publish(world.prediction())
            await bus.publish(world.prediction(market=B))

            async def skipped() -> bool:
                found = await entries(redis, Stream.STRAT_DECISIONS)
                return {d.payload.reason.split(":")[0] for d in found} == {"book_stale"} and (
                    len(found) == 2
                )

            await until(skipped)  # neither has a usable book yet
            await bus.publish(envelope(world, world.book()))

            async def asked() -> bool:
                return len(await entries(redis, Stream.STRAT_INTENTS)) == 1

            await until(asked)
        finally:
            service.stop()
            await task

    scenario(world, redis_url, body)


def test_only_the_newest_book_in_a_backlog_is_used(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: StrategyService) -> None:
        bus = RedisPublisher(redis)
        await service.runner.on_prediction(world.prediction())
        await service.start()
        await bus.publish(envelope(world, world.book()))  # a clear buy
        await bus.publish(envelope(world, world.book(bid="0.59", ask="0.61")))  # a fair price
        await service.step()
        assert await entries(redis, Stream.STRAT_INTENTS) == []

    scenario(world, redis_url, body)


def test_heartbeats_report_trouble_and_recovery(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: StrategyService) -> None:
        async def status() -> str:
            await service.heartbeat()
            beat = (await entries(redis, Stream.SYS_HEARTBEATS))[-1].payload
            assert isinstance(beat, Heartbeat) and beat.service is Source.STRATEGY
            return beat.status

        assert await status() == "degraded"  # still starting
        task = asyncio.create_task(service.run())
        try:

            async def ok() -> bool:
                world.advance(1)  # the next refresh is due
                return await status() == "ok"

            async def degraded() -> bool:
                world.advance(1)
                return await status() == "degraded"

            await until(ok)
            world.sql("ALTER TABLE bot_state RENAME TO gone")
            await until(degraded)
            world.sql("ALTER TABLE gone RENAME TO bot_state")
            await until(ok)
        finally:
            service.stop()
            await task

    scenario(world, redis_url, body)
