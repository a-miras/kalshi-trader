"""The risk service on a real Redis and database: the bus, restarts, heartbeats."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from common.bus import RedisPublisher, decode_entry
from common.enums import Mode, Source, Stream
from common.events import Envelope, Heartbeat, new_envelope
from risk.config import load_risk_settings
from risk.service import GROUP, RiskEngine, RiskService
from tests.risk.conftest import A1, World

pytestmark = pytest.mark.integration


async def entries(redis: Redis, stream: Stream) -> list[Envelope[Any]]:
    found: Any = await redis.xrange(stream.value)
    return [decode_entry(fields) for _, fields in found or []]


async def until(check: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(15):
        while not await check():
            await asyncio.sleep(0.02)


def scenario(world: World, url: str, body: Callable[[Redis, RiskService], Awaitable[None]]) -> None:
    async def run(engine: RiskEngine) -> None:
        redis = Redis.from_url(url)
        config = load_risk_settings(env_file=None)
        service = RiskService(
            engine=engine, redis=redis, publisher=RedisPublisher(redis), config=config
        )
        try:
            await body(redis, service)
        finally:
            await redis.aclose()

    world.with_engine(run, books=False)


def test_intents_are_answered_on_the_bus(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: RiskService) -> None:
        bus = RedisPublisher(redis)
        first = world.intent()
        # Waiting before the engine starts, with no book: rejected, not lost.
        await bus.publish(first)
        await redis.xadd(Stream.STRAT_INTENTS.value, {"event": "not json"})
        other_mode = first.model_copy(update={"mode": Mode.LIVE})
        await bus.publish(other_mode)
        task = asyncio.create_task(service.run())
        try:

            async def rejected() -> bool:
                return len(await entries(redis, Stream.RISK_REJECTED)) == 1

            await until(rejected)

            async def book_seen() -> bool:
                book = new_envelope(world.book(A1), source=Source.INGESTER, mode=world.mode)
                await bus.publish(book)
                return A1 in service.engine._books

            await until(book_seen)
            second = world.intent()
            await bus.publish(second)

            async def approved() -> bool:
                return len(await entries(redis, Stream.RISK_APPROVED)) == 1

            await until(approved)
            [answer] = await entries(redis, Stream.RISK_APPROVED)
            assert answer.correlation_id == second.correlation_id
            assert answer.payload.intent == second.payload

            async def all_acknowledged() -> bool:
                pending: Any = await redis.xpending(Stream.STRAT_INTENTS.value, GROUP)
                return bool(pending["pending"] == 0)

            await until(all_acknowledged)
        finally:
            service.stop()
            await task
        assert len(await entries(redis, Stream.RISK_REJECTED)) == 1

    scenario(world, redis_url, body)


def test_a_crash_before_publishing_repeats_the_saved_verdict(world: World, redis_url: str) -> None:
    class Broken:
        async def publish(self, envelope: Envelope[Any]) -> None:
            raise ConnectionError("bus down")

    async def body(redis: Redis, service: RiskService) -> None:
        stream = Stream.STRAT_INTENTS.value
        await redis.xgroup_create(stream, GROUP, id="0", mkstream=True)
        service.engine.note_book(world.book(A1))
        envelope = world.intent()
        await RedisPublisher(redis).publish(envelope)
        service._publisher = Broken()
        with pytest.raises(ConnectionError):
            await service.process(">")
        assert world.decision(envelope.payload).risk_verdict is not None
        assert await entries(redis, Stream.RISK_APPROVED) == []

        service._publisher = RedisPublisher(redis)
        assert await service.process("0") == 1
        assert await service.process("0") == 0
        [answer] = await entries(redis, Stream.RISK_APPROVED)
        assert answer.payload.intent == envelope.payload

    scenario(world, redis_url, body)


def test_heartbeats_say_whether_it_can_approve(world: World, redis_url: str) -> None:
    async def beat(redis: Redis, service: RiskService) -> Heartbeat:
        await service.monitor()
        await service.heartbeat()
        payload = (await entries(redis, Stream.SYS_HEARTBEATS))[-1].payload
        assert isinstance(payload, Heartbeat)
        assert payload.service is Source.RISK
        return payload

    async def body(redis: Redis, service: RiskService) -> None:
        assert (await beat(redis, service)).status == "ok"
        world.sql("DELETE FROM pnl_daily")
        unknown = await beat(redis, service)
        assert (unknown.status, unknown.detail) == ("degraded", "bankroll: unknown")
        world.sql("ALTER TABLE bot_state RENAME TO gone")
        broken = await beat(redis, service)
        assert broken.detail == "loss limits not checked: ProgrammingError"

    scenario(world, redis_url, body)


def test_the_monitor_publishes_a_trip(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: RiskService) -> None:
        world.pnl("900")
        await service.monitor()
        [alert] = await entries(redis, Stream.SYS_ALERTS)
        assert alert.payload.title == "Trading stopped (paper)"

    scenario(world, redis_url, body)
