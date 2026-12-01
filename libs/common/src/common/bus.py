"""Publishing events to the Redis Streams bus.

Each event is one stream entry with a single field, ``event``, holding the JSON
envelope from :func:`common.events.encode`. The stream is the event type's
stream from :data:`common.events.EVENT_SPECS` (ADR 0005). Consumers read it
back with :func:`decode_entry`.

Services depend on the :class:`Publisher` protocol, so tests and backtests can
pass :class:`InMemoryPublisher` instead of Redis.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from redis.asyncio import Redis

from common.enums import Stream
from common.events import Envelope, decode, encode

__all__ = [
    "DEFAULT_MAXLEN",
    "ENTRY_FIELD",
    "InMemoryPublisher",
    "Publisher",
    "RedisPublisher",
    "decode_entry",
]

ENTRY_FIELD = "event"
"""The stream entry field that holds the JSON envelope."""

DEFAULT_MAXLEN: dict[Stream, int] = {Stream.MD_BOOKS: 200_000, Stream.MD_TRADES: 200_000}
"""Approximate length caps for high-volume streams. The database is the record
of history; streams only need to cover consumers catching up after a restart."""


class Publisher(Protocol):
    """Something that puts events on the bus."""

    async def publish(self, envelope: Envelope[Any]) -> None: ...


class RedisPublisher:
    """Publishes envelopes with ``XADD`` to their type's stream."""

    def __init__(self, redis: Redis, maxlen: Mapping[Stream, int] | None = None) -> None:
        self._redis = redis
        self._maxlen = dict(DEFAULT_MAXLEN if maxlen is None else maxlen)

    @classmethod
    def from_url(cls, url: str, **kwargs: Any) -> RedisPublisher:
        return cls(Redis.from_url(url), **kwargs)

    async def publish(self, envelope: Envelope[Any]) -> None:
        stream = envelope.stream
        await self._redis.xadd(
            stream.value,
            {ENTRY_FIELD: encode(envelope)},
            maxlen=self._maxlen.get(stream),
            approximate=True,
        )

    async def aclose(self) -> None:
        await self._redis.aclose()


class InMemoryPublisher:
    """Keeps published envelopes in a list. For tests and backtests."""

    def __init__(self) -> None:
        self.published: list[Envelope[Any]] = []

    async def publish(self, envelope: Envelope[Any]) -> None:
        # Round-trip through JSON so tests catch anything that wouldn't survive the bus.
        self.published.append(decode(encode(envelope)))

    def of_type(self, event_type: str) -> list[Envelope[Any]]:
        return [e for e in self.published if e.type == event_type]


def decode_entry(fields: Mapping[bytes | str, bytes | str]) -> Envelope[Any]:
    """Parse one stream entry (as returned by ``XREAD``/``XRANGE``) into an envelope."""
    for key, value in fields.items():
        name = key.decode() if isinstance(key, bytes) else key
        if name == ENTRY_FIELD:
            return decode(value)
    raise ValueError(f"stream entry has no {ENTRY_FIELD!r} field")
