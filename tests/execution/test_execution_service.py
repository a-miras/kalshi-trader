"""The execution service on a real Redis and database."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from common.bus import RedisPublisher, decode_entry
from common.enums import Mode, OrderStatus, Source, Stream
from common.events import Envelope, Payload, new_envelope
from execution.manager import OrderManager
from execution.service import GROUP, ExecutionService
from tests.execution.conftest import World, types

pytestmark = pytest.mark.integration


async def entries(redis: Redis, stream: Stream) -> list[Envelope[Any]]:
    found: Any = await redis.xrange(stream.value)
    return [decode_entry(fields) for _, fields in found or []]


async def until(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(15):
        while not await asyncio.to_thread(check):
            await asyncio.sleep(0.02)


def scenario(
    world: World, url: str, body: Callable[[Redis, ExecutionService], Awaitable[None]]
) -> None:
    async def run(manager: OrderManager) -> None:
        redis = Redis.from_url(url)
        service = ExecutionService(
            manager=manager,
            redis=redis,
            publisher=RedisPublisher(redis),
            config=world.config,
            paper=world.paper if world.mode is Mode.PAPER else None,
        )
        try:
            await body(redis, service)
        finally:
            await redis.aclose()

    world.with_manager(run)


def test_from_approval_to_fill_to_shutdown(world: World, redis_url: str) -> None:
    first, second = world.approval(), world.approval()

    async def body(redis: Redis, service: ExecutionService) -> None:
        bus = RedisPublisher(redis)

        async def market(payload: Payload) -> None:
            await bus.publish(new_envelope(payload, source=Source.INGESTER, mode=world.mode))

        await redis.xadd(Stream.RISK_APPROVED.value, {"event": "not json"})
        await bus.publish(first.model_copy(update={"mode": Mode.LIVE}))
        await bus.publish(first)
        await bus.publish(first)  # delivered twice
        task = asyncio.create_task(service.run())
        try:
            await until(lambda: [o.status for o in world.orders()] == [OrderStatus.RESTING])
            await until(lambda: len(service._market_position) == 2)
            await market(world.trade("0.50", "5"))
            await until(lambda: len(world.fills()) == 1)
            world.quote()
            await bus.publish(second)
            await until(lambda: len(world.orders()) == 2)
            pending: Any = await redis.xpending(Stream.RISK_APPROVED.value, GROUP)
            await until(lambda: world.orders()[1].status is OrderStatus.RESTING)
            assert pending["pending"] <= 1
        finally:
            service.stop()
            await task
        assert types(await entries(redis, Stream.EXEC_FILLS)) == ["fill"]
        last = (await entries(redis, Stream.EXEC_ORDERS))[-1]
        assert (last.type, last.payload.reason) == (
            "order.canceled",
            "the execution service stopped",
        )

    scenario(world, redis_url, body)
    assert [o.status for o in world.orders()] == [OrderStatus.EXECUTED, OrderStatus.CANCELED]


def test_a_crash_before_publishing_does_not_place_again(demo: World, redis_url: str) -> None:
    approval = demo.approval()

    class Broken:
        async def publish(self, envelope: Envelope[Any]) -> None:
            raise ConnectionError("bus down")

    async def body(redis: Redis, service: ExecutionService) -> None:
        await redis.xgroup_create(Stream.RISK_APPROVED.value, GROUP, id="0", mkstream=True)
        await RedisPublisher(redis).publish(approval)
        good, service._publisher = service._publisher, Broken()
        with pytest.raises(ConnectionError):
            await service.process(">")
        service._publisher = good
        assert await service.process("0") == 1
        assert await service.process("0") == 0
        assert types(await entries(redis, Stream.EXEC_ORDERS)) == ["order.resting"]

    scenario(demo, redis_url, body)
    assert len(demo.kalshi.orders) == 1


def test_heartbeats_say_what_is_wrong(world: World, redis_url: str) -> None:
    async def beat(redis: Redis, service: ExecutionService) -> tuple[str, str | None]:
        await service.monitor()
        await service.heartbeat()
        payload = (await entries(redis, Stream.SYS_HEARTBEATS))[-1].payload
        assert payload.service is Source.EXECUTION
        return payload.status, payload.detail

    async def body(redis: Redis, service: ExecutionService) -> None:
        assert await beat(redis, service) == ("ok", "following orders")
        world.sql("ALTER TABLE bot_state RENAME TO gone")
        assert await beat(redis, service) == (
            "degraded",
            "orders not checked: ProgrammingError",
        )

    scenario(world, redis_url, body)
