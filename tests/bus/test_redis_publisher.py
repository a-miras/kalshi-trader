"""RedisPublisher against a real Redis (throwaway container, same image as compose)."""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from redis.asyncio import Redis
from testcontainers.community.redis import RedisContainer

from common.bus import ENTRY_FIELD, RedisPublisher, decode_entry
from common.enums import MarketStatus, Mode, Source, Stream
from common.events import MarketStatusChanged, new_envelope

pytestmark = pytest.mark.integration

REDIS_IMAGE = "redis:8.12.0-alpine"  # keep in sync with infra/docker-compose.yml
NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def redis_url() -> Iterator[str]:
    container = RedisContainer(REDIS_IMAGE)
    try:
        container.start()
    except Exception as exc:  # Docker missing or not running
        pytest.fail(f"Redis tests need Docker: {type(exc).__name__}: {exc}", pytrace=False)
    try:
        host, port = container.get_container_host_ip(), container.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"
    finally:
        container.stop()


def test_events_go_to_their_stream_as_one_json_field(redis_url: str) -> None:
    async def scenario() -> None:
        publisher = RedisPublisher.from_url(redis_url)
        envelope = new_envelope(
            MarketStatusChanged(market_ticker="KXHIGHNY-26DEC01-B45.5", status=MarketStatus.OPEN),
            source=Source.INGESTER,
            mode=Mode.PAPER,
            ts=NOW,
        )
        await publisher.publish(envelope)
        await publisher.aclose()

        redis = Redis.from_url(redis_url)
        entries = await redis.xrange(Stream.MD_STATUS.value)
        await redis.aclose()
        assert entries is not None and len(entries) == 1
        _, fields = entries[0]
        assert fields is not None and set(fields) == {ENTRY_FIELD.encode()}
        assert decode_entry(fields) == envelope

    asyncio.run(scenario())


def test_streams_are_capped(redis_url: str) -> None:
    async def scenario() -> None:
        publisher = RedisPublisher.from_url(redis_url, maxlen={Stream.MD_STATUS: 10})
        for _ in range(500):
            await publisher.publish(
                new_envelope(
                    MarketStatusChanged(market_ticker="T", status=MarketStatus.OPEN),
                    source=Source.INGESTER,
                    mode=Mode.PAPER,
                )
            )
        await publisher.aclose()
        redis = Redis.from_url(redis_url)
        length = await redis.xlen(Stream.MD_STATUS.value)
        await redis.aclose()
        assert length < 500  # trimmed (approximately) to the cap

    asyncio.run(scenario())
