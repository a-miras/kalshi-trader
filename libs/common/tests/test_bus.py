"""Bus entry format (ADR 0005) and the in-memory publisher."""

import asyncio
from datetime import UTC, datetime

import pytest

from common.bus import ENTRY_FIELD, InMemoryPublisher, decode_entry
from common.enums import MarketStatus, Mode, Source
from common.events import Envelope, MarketStatusChanged, encode, new_envelope

NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


def _envelope() -> Envelope[MarketStatusChanged]:
    payload = MarketStatusChanged(market_ticker="KXHIGHNY-26DEC01-B45.5", status=MarketStatus.OPEN)
    return new_envelope(payload, source=Source.INGESTER, mode=Mode.PAPER, ts=NOW)


def test_decode_entry_accepts_bytes_and_str_fields() -> None:
    envelope = _envelope()
    raw = encode(envelope)
    assert decode_entry({ENTRY_FIELD.encode(): raw.encode()}) == envelope
    assert decode_entry({ENTRY_FIELD: raw}) == envelope


def test_decode_entry_without_event_field() -> None:
    with pytest.raises(ValueError, match="no 'event' field"):
        decode_entry({"data": "{}"})


def test_in_memory_publisher_round_trips_through_json() -> None:
    bus = InMemoryPublisher()
    envelope = _envelope()
    asyncio.run(bus.publish(envelope))
    assert bus.of_type("market.status") == [envelope]
    assert bus.of_type("book.updated") == []
