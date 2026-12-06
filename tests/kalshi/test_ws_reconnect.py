"""WP0.4 acceptance: the WebSocket manager recovers from disconnects and gaps (fake server)."""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Coroutine
from decimal import Decimal
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from common.enums import Side
from common.money import Price
from kalshi_client.errors import KalshiAuthError
from kalshi_client.rate_limit import Backoff
from kalshi_client.signer import Signer
from kalshi_client.ws import (
    ChannelMessage,
    ConnectionChanged,
    KalshiWebSocket,
    Resyncing,
    WsEvent,
)
from tests.fake_kalshi.server import FakeKalshiServer, wait_until

TICKER = "KXHIGHNY-26DEC01-B45.5"
FAST = Backoff(base=0.01, cap=0.05)


def _books() -> dict[str, dict[str, dict[str, Decimal]]]:
    return {
        TICKER: {
            "yes": {"0.4000": Decimal("25.00"), "0.4200": Decimal("10.00")},
            "no": {"0.5500": Decimal("5.00")},
        }
    }


def _client_view(manager: KalshiWebSocket) -> dict[str, dict[str, Decimal]]:
    book = manager.books[TICKER]
    return {
        side.value: {price.to_kalshi(): count for price, count in book.bids(side)}
        for side in (Side.YES, Side.NO)
    }


@contextlib.asynccontextmanager
async def _running(manager: KalshiWebSocket) -> AsyncIterator[list[WsEvent]]:
    events: list[WsEvent] = []

    async def pump() -> None:
        async for event in manager.events():
            events.append(event)

    task = asyncio.create_task(pump())
    try:
        yield events
    finally:
        manager.close()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _run(scenario: Callable[[Signer, Ed25519PrivateKey], Coroutine[Any, Any, None]]) -> None:
    key = Ed25519PrivateKey.generate()
    asyncio.run(scenario(Signer("test-key", key), key))


def test_snapshot_then_deltas_build_the_book() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager):
                await wait_until(lambda: manager.is_synced(TICKER))
                book = manager.books[TICKER]
                assert book.best_bid(Side.YES) == Price("0.42")
                assert book.best_ask(Side.YES) == Price("0.45")  # $1 - best NO bid 0.55
                await server.push_delta(TICKER, "yes", "0.4200", "-10.00")  # level removed
                await server.push_delta(TICKER, "no", "0.5700", "3.50")  # fractional count
                await wait_until(lambda: _client_view(manager) == server.truth(TICKER))
                assert book.best_bid(Side.YES) == Price("0.40")
                assert book.best_ask(Side.YES) == Price("0.43")

    _run(scenario)


def test_reconnects_resubscribes_and_resyncs_after_disconnect() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager) as events:
                await wait_until(lambda: manager.is_synced(TICKER))
                await server.push_delta(TICKER, "yes", "0.4100", "7.00")
                await wait_until(lambda: _client_view(manager) == server.truth(TICKER))

                await server.drop_all()
                # The book changes while the client may be offline: it must not miss it.
                await server.push_delta(TICKER, "yes", "0.4000", "-25.00")
                await server.push_delta(TICKER, "no", "0.5600", "2.00")

                await wait_until(
                    lambda: (
                        manager.connections == 2
                        and manager.is_synced(TICKER)
                        and _client_view(manager) == server.truth(TICKER)
                    )
                )
                assert server.accepted_handshakes == 2  # re-signed with a fresh timestamp
                assert server.subscribe_count() == 2  # resubscribed after reconnect
                assert any(isinstance(e, ConnectionChanged) and not e.connected for e in events)

    _run(scenario)


def test_book_is_marked_unsynced_while_disconnected() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            # A long backoff keeps the client offline long enough to observe it.
            manager = KalshiWebSocket(
                server.url, signer, [TICKER], backoff=Backoff(base=0.5, cap=0.5)
            )
            async with _running(manager) as events:
                await wait_until(lambda: manager.is_synced(TICKER))
                await server.drop_all()
                await wait_until(
                    lambda: any(
                        isinstance(e, ConnectionChanged) and not e.connected for e in events
                    )
                )
                assert not manager.is_synced(TICKER)
                await wait_until(lambda: manager.is_synced(TICKER))

    _run(scenario)


def test_sequence_gap_triggers_snapshot_request() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager) as events:
                await wait_until(lambda: manager.is_synced(TICKER))
                await server.push_delta(TICKER, "yes", "0.4300", "4.00", skip_seq=True)
                await wait_until(
                    lambda: (
                        server.snapshot_requests() == 1
                        and manager.is_synced(TICKER)
                        and _client_view(manager) == server.truth(TICKER)
                    )
                )
                assert manager.connections == 1  # recovered without reconnecting
                assert any(isinstance(e, Resyncing) for e in events)
                # Later deltas apply normally on the resynced book.
                await server.push_delta(TICKER, "yes", "0.4300", "-1.00")
                await wait_until(lambda: _client_view(manager) == server.truth(TICKER))

    _run(scenario)


def test_reconnects_if_snapshot_never_arrives_after_gap() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(
                server.url, signer, [TICKER], backoff=FAST, resync_timeout=0.2
            )
            async with _running(manager):
                await wait_until(lambda: manager.is_synced(TICKER))
                server.ignore_snapshot_requests = True
                await server.push_delta(TICKER, "no", "0.5500", "1.00", skip_seq=True)
                await wait_until(lambda: manager.connections == 2, timeout=5)
                await wait_until(
                    lambda: (
                        manager.is_synced(TICKER) and _client_view(manager) == server.truth(TICKER)
                    )
                )

    _run(scenario)


def test_bad_signature_is_an_auth_error_not_a_retry_loop() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        wrong = Signer("test-key", Ed25519PrivateKey.generate())
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(server.url, wrong, [TICKER], backoff=FAST)
            with pytest.raises(KalshiAuthError):
                async for _ in manager.events():
                    pass
            assert server.rejected_handshakes == 1

    _run(scenario)


def test_extra_and_global_channels_are_subscribed() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(
                server.url,
                signer,
                [TICKER],
                extra_channels=["trade"],
                global_channels=["market_lifecycle_v2"],
                backoff=FAST,
            )
            async with _running(manager) as events:
                await wait_until(lambda: manager.is_synced(TICKER))
                await wait_until(lambda: server.subscribe_count() == 3)
                await server.push_trade(TICKER, "0.4200", "1.00")
                await server.push_lifecycle("ANY-MARKET", "activated")
                await wait_until(
                    lambda: (
                        {e.type for e in events if isinstance(e, ChannelMessage)}
                        == {"trade", "market_lifecycle_v2"}
                    )
                )
            subscribes = [c["params"] for c in server.commands if c["cmd"] == "subscribe"]
            assert subscribes[1] == {"channels": ["trade"], "market_tickers": [TICKER]}
            assert subscribes[2] == {"channels": ["market_lifecycle_v2"]}  # no market filter

    _run(scenario)


def test_deltas_that_overtake_their_snapshot_are_not_lost() -> None:
    """Real Kalshi: a market maker moves its quotes just as we subscribe. The deltas
    (newer clock) reach us before the snapshot (older clock); they must be replayed
    on top of it, not dropped. Dropping them left whole ladders 1-3 cents off."""

    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            # Requote: 25 @ 0.40 moves to 0.42, and 5 @ 0.55 (NO) moves to 0.57.
            server.race_next_snapshot(
                TICKER,
                [
                    ("yes", "0.4000", "-25.00"),
                    ("yes", "0.4200", "25.00"),
                    ("no", "0.5500", "-5.00"),
                    ("no", "0.5700", "5.00"),
                ],
            )
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager) as events:
                await wait_until(lambda: manager.is_synced(TICKER))
                assert _client_view(manager) == server.truth(TICKER)
                assert not any(isinstance(e, Resyncing) for e in events)

    _run(scenario)


def test_several_deltas_from_one_exchange_event_are_all_applied() -> None:
    """Real Kalshi: an amended quote or a trade sends several deltas with the same
    clock. Treating the second as already applied left local books one contract
    short of REST ("local None, rest 1.00") and caused "count would be -1" resyncs."""

    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager) as events:
                await wait_until(lambda: manager.is_synced(TICKER))
                # Amend: 1 contract moves from 0.40 to 0.41; a NO quote appears too.
                await server.push_event(
                    TICKER,
                    [
                        ("yes", "0.4000", "-1.00"),
                        ("yes", "0.4100", "1.00"),
                        ("no", "0.5800", "1.00"),
                    ],
                )
                await wait_until(lambda: _client_view(manager) == server.truth(TICKER))
                # Then that contract leaves: would go negative if the +1 was skipped.
                await server.push_event(TICKER, [("yes", "0.4100", "-1.00")])
                await server.push_delta(TICKER, "no", "0.5500", "1.00")
                await wait_until(lambda: _client_view(manager)["no"].get("0.5500") == Decimal(6))
                assert _client_view(manager) == server.truth(TICKER)
                assert not any(isinstance(e, Resyncing) for e in events)

    _run(scenario)


def test_deltas_already_in_the_snapshot_are_not_applied_twice() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            server.race_next_snapshot(
                TICKER,
                [("yes", "0.4200", "5.00"), ("yes", "0.4100", "2.00")],
                deltas_first=False,
            )
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager):
                await wait_until(lambda: manager.is_synced(TICKER))
                await server.push_delta(TICKER, "no", "0.5500", "1.00")  # a normal delta after
                await wait_until(lambda: _client_view(manager) == server.truth(TICKER))
                assert _client_view(manager)["yes"]["0.4200"] == Decimal("15.00")

    _run(scenario)


def test_a_resync_snapshot_also_replays_deltas_that_overtook_it() -> None:
    async def scenario(signer: Signer, key: Ed25519PrivateKey) -> None:
        async with FakeKalshiServer(key.public_key(), _books()) as server:
            manager = KalshiWebSocket(server.url, signer, [TICKER], backoff=FAST)
            async with _running(manager):
                await wait_until(lambda: manager.is_synced(TICKER))
                server.race_next_snapshot(
                    TICKER, [("yes", "0.4200", "-10.00"), ("yes", "0.4300", "10.00")]
                )
                await server.push_delta(TICKER, "no", "0.5600", "1.00", skip_seq=True)
                await wait_until(lambda: server.snapshot_requests() >= 1)
                await wait_until(lambda: manager.is_synced(TICKER))
                await wait_until(lambda: _client_view(manager) == server.truth(TICKER))

    _run(scenario)
