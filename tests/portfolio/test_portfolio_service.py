"""The portfolio service on a real Redis and database, and the demo check."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from common.bus import RedisPublisher, decode_entry
from common.enums import Action, Side, Source, Stream
from common.events import Envelope, Fill, Heartbeat, new_envelope
from common.money import Count, Money, Price
from portfolio.demo_check import CheckError, run_check
from portfolio.service import PortfolioService
from portfolio.tracker import StartingCashError, Tracker
from tests.portfolio.conftest import World
from tests.risk.conftest import A1, B1

pytestmark = pytest.mark.integration


async def entries(redis: Redis, stream: Stream) -> list[Envelope[Any]]:
    found: Any = await redis.xrange(stream.value)
    return [decode_entry(fields) for _, fields in found or []]


async def until(check: Callable[[], Awaitable[bool]]) -> None:
    async with asyncio.timeout(15):
        while not await check():
            await asyncio.sleep(0.02)


def scenario(
    world: World, url: str, body: Callable[[Redis, PortfolioService], Awaitable[None]]
) -> None:
    async def run(tracker: Tracker) -> None:
        redis = Redis.from_url(url)
        service = PortfolioService(
            tracker=tracker, redis=redis, publisher=RedisPublisher(redis), config=world.config
        )
        try:
            await body(redis, service)
        finally:
            await redis.aclose()

    world.with_tracker(run)


def test_a_fill_on_the_bus_updates_the_position_at_once(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: PortfolioService) -> None:
        task = asyncio.create_task(service.run())
        try:

            async def started() -> bool:
                return service.tracker.trusted and not service._new_fill.is_set()

            await until(started)
            world.fill("0.40", "10")
            # The refresh interval is 30 s, so only the event can be this fast.
            fill = Fill(
                fill_id="fill-1",
                client_order_id=world.intent().payload.intent_id,
                exchange_order_id="ord-1",
                market_ticker=A1,
                side=Side.YES,
                action=Action.BUY,
                price=Price("0.40"),
                count=Count(10),
                fee=Money(0),
                is_taker=True,
                exchange_ts=world.now,
            )

            async def published() -> bool:
                await redis.xadd(Stream.EXEC_FILLS.value, {"event": "not json"})
                await RedisPublisher(redis).publish(
                    new_envelope(fill, source=Source.EXECUTION, mode=world.mode)
                )
                return len(await entries(redis, Stream.PORTFOLIO_POSITIONS)) == 1

            await until(published)
        finally:
            service.stop()
            await task
        [event] = await entries(redis, Stream.PORTFOLIO_POSITIONS)
        assert (event.source, event.payload.market_ticker) == (Source.PORTFOLIO, A1)

    scenario(world, redis_url, body)


def test_one_step_makes_a_new_account_usable(world: World, redis_url: str) -> None:
    async def body(redis: Redis, service: PortfolioService) -> None:
        await service.step()
        assert world.today().ending_equity == Money(1000)

    scenario(world, redis_url, body)


def test_heartbeats_say_what_is_wrong(world: World, redis_url: str) -> None:
    async def beat(redis: Redis, service: PortfolioService) -> Heartbeat:
        await service.heartbeat()
        payload = (await entries(redis, Stream.SYS_HEARTBEATS))[-1].payload
        assert isinstance(payload, Heartbeat)
        assert payload.service is Source.PORTFOLIO
        return payload

    async def body(redis: Redis, service: PortfolioService) -> None:
        first = await beat(redis, service)
        assert (first.status, first.detail) == ("degraded", "records not checked yet")
        await service.step()
        assert (await beat(redis, service)).status == "ok"

    scenario(world, redis_url, body)


def test_a_changed_starting_cash_stops_the_service(world: World, redis_url: str) -> None:
    world.track()
    world.config = world.config.model_copy(update={"paper_starting_cash": Money(5)})

    async def body(redis: Redis, service: PortfolioService) -> None:
        with pytest.raises(StartingCashError):
            await asyncio.wait_for(service.run(), 10)

    scenario(world, redis_url, body)


# --------------------------------------------------------------------- demo check


def check(world: World) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        async with world.kalshi.client(max_retries=0) as client:
            return await run_check(client)

    return asyncio.run(run())


def test_the_demo_check_compares_everything(demo: World) -> None:
    with pytest.raises(CheckError, match="no trades yet"):
        check(demo)
    demo.fill("0.40", "10", fee="0.17")
    demo.fill("0.50", "10", action=Action.SELL, fee="0.18")
    demo.fill("0.30", "2", market=B1, side=Side.NO, fee="0.03")
    demo.kalshi.settlements = [
        {
            "ticker": B1,
            "market_result": "no",
            "revenue": 200,
            "fee_cost": "0.0300",
            "settled_time": demo.now.isoformat(),
        }
    ]
    summary = check(demo)
    assert summary["realized_before_fees"] == "2.4000"
    assert (summary["trades"], summary["settled"], summary["fees"]) == (3, 1, "0.3800")
    demo.kalshi.settlements[0]["revenue"] = 100
    with pytest.raises(CheckError, match="Kalshi paid 100 cents"):
        check(demo)
