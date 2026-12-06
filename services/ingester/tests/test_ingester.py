"""WP1.1 acceptance, against the fake Kalshi WebSocket and REST API.

Local books must match the exchange (here: the fake server's true books, served
over both WebSocket and REST) and stay matched through forced disconnects and
sequence gaps. Trades missed during an outage are backfilled exactly once.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.fake_kalshi.catalog import CLOSED, SERIES, T1, T2, books, catalog, market
from tests.fake_kalshi.rest import FakeKalshiRest
from tests.fake_kalshi.server import FakeKalshiServer, wait_until

from common.bus import InMemoryPublisher
from common.enums import MarketStatus, Mode, Side, Source
from common.events import Book, Heartbeat, MarketStatusChanged, PublicTrade
from common.money import Count
from ingester.config import IngesterSettings
from ingester.service import LIFECYCLE_CHANNEL, TRADE_CHANNEL, Ingester
from ingester.store import InMemoryStore
from ingester.verify import CheckResult
from kalshi_client.rate_limit import Backoff
from kalshi_client.signer import Signer
from kalshi_client.ws import KalshiWebSocket

FAST = Backoff(base=0.01, cap=0.05)


@dataclass
class Harness:
    server: FakeKalshiServer
    rest: FakeKalshiRest
    ingester: Ingester
    store: InMemoryStore
    bus: InMemoryPublisher

    def local(self, ticker: str) -> dict[str, dict[str, Decimal]]:
        assert self.ingester.ws is not None
        book = self.ingester.ws.books[ticker]
        return {
            side.value: {price.to_kalshi(): count for price, count in book.bids(side)}
            for side in (Side.YES, Side.NO)
        }

    def matches(self, ticker: str) -> bool:
        ws = self.ingester.ws
        return (
            ws is not None
            and ticker in ws.books
            and ws.books[ticker].synced
            and self.local(ticker) == self.server.truth(ticker)
        )

    def all_match(self) -> bool:
        return all(self.matches(t) for t in self.ingester.tickers) and bool(self.ingester.tickers)

    def trades(self) -> list[PublicTrade]:
        return [e.payload for e in self.bus.of_type("trade.public")]

    def last_book(self, ticker: str) -> Book:
        books: list[Book] = [e.payload for e in self.bus.of_type("book.updated")]
        return [b for b in books if b.market_ticker == ticker][-1]


def config(**overrides: Any) -> IngesterSettings:
    values: dict[str, Any] = {
        "series": (SERIES,),
        "snapshot_interval": 3600.0,
        "catalog_refresh_interval": 3600.0,
        "verify_interval": 0.05,
        "verify_retry_delay": 0.05,
        "heartbeat_interval": 0.05,
        "metrics_port": 0,
        **overrides,
    }
    return IngesterSettings.model_validate(values)


@contextlib.asynccontextmanager
async def running(
    before_start: Callable[[FakeKalshiServer], None] | None = None, **overrides: Any
) -> AsyncIterator[Harness]:
    key = Ed25519PrivateKey.generate()
    series, events = catalog()
    async with FakeKalshiServer(key.public_key(), books()) as server:
        if before_start is not None:
            before_start(server)
        rest = FakeKalshiRest(series=series, events=events, market_data=server)

        def ws_factory(tickers: Sequence[str]) -> KalshiWebSocket:
            return KalshiWebSocket(
                server.url,
                Signer("test-key", key),
                tickers,
                extra_channels=(TRADE_CHANNEL,),
                global_channels=(LIFECYCLE_CHANNEL,),
                backoff=FAST,
            )

        store, bus = InMemoryStore(), InMemoryPublisher()
        async with rest.client() as client:
            ingester = Ingester(
                config=config(**overrides),
                mode=Mode.PAPER,
                rest=client,
                ws_factory=ws_factory,
                store=store,
                publisher=bus,
                backfill_delay=0.05,
            )
            task = asyncio.create_task(ingester.run())
            harness = Harness(server, rest, ingester, store, bus)
            try:
                await wait_until(harness.all_match)
                yield harness
            finally:
                ingester.stop()
                await asyncio.wait_for(task, 5)


def run(scenario: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(scenario())


# --------------------------------------------------------------------- catalog


def test_catalog_is_synced_and_only_live_markets_are_streamed() -> None:
    async def scenario() -> None:
        async with running() as h:
            assert h.ingester.tickers == (T1, T2)  # the determined market isn't streamed
            assert set(h.store.markets) == {T1, T2, CLOSED}  # no-close-time market skipped
            assert h.store.markets[CLOSED]["result"] is Side.NO
            assert h.store.markets[T1]["raw"]["some_new_field"] == {"kept": True}
            assert h.store.events["KXHIGHNY-26DEC01"]["mutually_exclusive"] is True
            assert "markets" not in h.store.events["KXHIGHNY-26DEC01"]["raw"]
            assert h.store.series[SERIES]["category"] == "Climate and Weather"

    run(scenario)


# --------------------------------------------------------------------- books


def test_books_match_the_exchange_and_are_published() -> None:
    async def scenario() -> None:
        async with running() as h:
            await h.server.push_delta(T1, "yes", "0.4200", "-10.00")  # level removed
            await h.server.push_delta(T1, "no", "0.5700", "3.50")  # fractional count
            await h.server.push_delta(T2, "yes", "0.1100", "0.25")
            await wait_until(h.all_match)
            await wait_until(lambda: h.last_book(T1).best_yes_ask() is not None)
            book = h.last_book(T1)
            assert [(str(lvl.price), lvl.count) for lvl in book.no_bids] == [
                ("0.5700", Count("3.50")),
                ("0.5500", Count(5)),
            ]
            envelope = h.bus.of_type("book.updated")[-1]
            assert envelope.source is Source.INGESTER and envelope.mode is Mode.PAPER
            # Initial exchange snapshots were stored.
            assert {b.market_ticker for b in h.store.books} == {T1, T2}

    run(scenario)


def test_local_books_match_rest_snapshots() -> None:
    """The acceptance check itself: every comparison with REST matches."""

    async def scenario() -> None:
        async with running() as h:
            for i in range(5):
                await h.server.push_delta(T1, "yes", "0.3900", "1.00")
                await h.server.push_delta(T2, "no", "0.8500", f"-{i % 2}.50")
                await asyncio.sleep(0.03)
            await wait_until(lambda: h.ingester.check_stats.match >= 6)
            assert h.ingester.check_stats.mismatch == 0, h.ingester.check_stats.mismatches

    run(scenario)


def test_quotes_moved_while_subscribing_still_match_rest() -> None:
    """Regression for the first demo book check (75% match rate): a market maker
    moved its ladder up 2 cents while we subscribed. The deltas overtook the
    snapshot and were dropped, so the local book kept the old prices for good."""

    def requote(server: FakeKalshiServer) -> None:
        server.race_next_snapshot(
            T1,
            [
                ("yes", "0.4000", "-25.00"),
                ("yes", "0.4200", "25.00"),
                ("no", "0.5500", "-5.00"),
                ("no", "0.5700", "5.00"),
            ],
        )
        server.race_next_snapshot(T2, [("no", "0.8500", "2.00")], deltas_first=False)

    async def scenario() -> None:
        async with running(before_start=requote) as h:
            assert h.server.truth(T1)["no"] == {"0.5700": Decimal("5.00")}
            await wait_until(lambda: h.ingester.check_stats.checked >= 6)
            assert h.ingester.check_stats.mismatch == 0, h.ingester.check_stats.mismatches

    run(scenario)


def test_a_book_that_really_differs_is_reported() -> None:
    async def scenario() -> None:
        async with running() as h:
            assert h.ingester.ws is not None
            # Corrupt our copy without telling the WebSocket manager.
            h.ingester.ws.books[T1].apply_delta(
                Side.YES,
                next(iter(p for p, _ in h.ingester.ws.books[T1].bids(Side.YES))),
                Decimal("1"),
            )
            await wait_until(lambda: h.ingester.check_stats.mismatch >= 1)
            assert T1 in h.ingester.check_stats.mismatches[0]

    run(scenario)


def test_survives_forced_disconnects() -> None:
    async def scenario() -> None:
        async with running() as h:
            for round_ in range(3):
                subscribes = h.server.subscribe_count()
                await h.server.drop_all()
                # The book changes while we're away; the fresh snapshot must bring it back.
                await h.server.push_delta(T1, "yes", "0.4100", f"{round_ + 1}.00")
                await wait_until(lambda s=subscribes: h.server.subscribe_count() > s)
                await wait_until(h.all_match)
            assert h.ingester.metrics.disconnects._value.get() >= 3

    run(scenario)


def test_recovers_from_sequence_gaps() -> None:
    async def scenario() -> None:
        async with running() as h:
            await h.server.push_delta(T1, "yes", "0.3000", "7.00", skip_seq=True)
            await wait_until(lambda: h.server.snapshot_requests() >= 1)
            await wait_until(h.all_match)
            await h.server.push_delta(T2, "no", "0.8600", "1.00")
            await wait_until(h.all_match)
            assert h.ingester.metrics.resyncs._value.get() >= 1

    run(scenario)


def test_snapshots_are_stored_on_a_timer() -> None:
    async def scenario() -> None:
        async with running(snapshot_interval=0.05) as h:
            before = len(h.store.books)
            await wait_until(lambda: len(h.store.books) >= before + 4)

    run(scenario)


# --------------------------------------------------------------------- trades


def test_trades_are_stored_and_published_once() -> None:
    async def scenario() -> None:
        async with running() as h:
            await h.server.push_trade(T1, "0.4300", "2.50", "yes")
            await h.server.push_trade("OTHER-MARKET", "0.5000", "1.00", "no")  # not ours
            await wait_until(lambda: len(h.trades()) == 1)
            trade = h.trades()[0]
            assert (trade.market_ticker, trade.count, trade.taker_side) == (
                T1,
                Count("2.5"),
                Side.YES,
            )
            assert len(h.store.trades) == 1

    run(scenario)


def test_trades_missed_while_disconnected_are_backfilled() -> None:
    async def scenario() -> None:
        async with running() as h:
            seen = await h.server.push_trade(T1, "0.4300", "1.00", "yes")
            await wait_until(lambda: len(h.trades()) == 1)
            subscribes = h.server.subscribe_count()
            await h.server.drop_all()
            missed = await h.server.push_trade(T2, "0.1200", "4.00", "no", broadcast=False)
            await wait_until(lambda: h.server.subscribe_count() > subscribes)
            await wait_until(lambda: len(h.trades()) == 2)
            await asyncio.sleep(0.2)  # any duplicate would have been published by now
            ids = [t.trade_id for t in h.trades()]
            assert ids == [seen.trade_id, missed.trade_id]
            assert h.ingester.metrics.trades.labels("backfill")._value.get() == 1

    run(scenario)


def test_a_gap_in_the_trade_channel_triggers_a_backfill() -> None:
    async def scenario() -> None:
        async with running() as h:
            await h.server.push_trade(T1, "0.4300", "1.00", "yes")
            await wait_until(lambda: len(h.trades()) == 1)
            await h.server.push_trade(T1, "0.4400", "2.00", "yes", broadcast=False)  # lost
            await h.server.push_trade(T1, "0.4500", "3.00", "no", skip_seq=True)
            await wait_until(lambda: len(h.trades()) == 3)
            assert sorted(t.count for t in h.trades()) == [Count(1), Count(2), Count(3)]

    run(scenario)


# --------------------------------------------------------------------- lifecycle and health


def test_lifecycle_changes_market_status() -> None:
    async def scenario() -> None:
        async with running() as h:
            await h.server.push_lifecycle(T1, "deactivated")
            await h.server.push_lifecycle(T2, "determined", result="yes")
            await h.server.push_lifecycle("SOMEONE-ELSES-MARKET", "settled", result="no")
            await wait_until(lambda: len(h.bus.of_type("market.status")) == 2)
            changes: list[MarketStatusChanged] = [e.payload for e in h.bus.of_type("market.status")]
            assert [(c.market_ticker, c.status, c.result) for c in changes] == [
                (T1, MarketStatus.PAUSED, None),
                (T2, MarketStatus.DETERMINED, Side.YES),
            ]
            assert h.store.markets[T2]["status"] is MarketStatus.DETERMINED

    run(scenario)


def test_a_new_market_is_picked_up_and_streamed() -> None:
    async def scenario() -> None:
        async with running() as h:
            new = "KXHIGHNY-26DEC01-B49.5"
            h.rest.events[0]["markets"].append(market(new))
            h.server.books[new] = {"yes": {"0.0500": Decimal("9.00")}, "no": {}}
            await h.server.push_lifecycle(new, "created")
            await wait_until(lambda: new in h.ingester.tickers)
            await wait_until(h.all_match)
            assert new in h.store.markets

    run(scenario)


def test_heartbeats_report_health() -> None:
    async def scenario() -> None:
        async with running() as h:
            await wait_until(lambda: bool(h.bus.of_type("heartbeat")))
            await wait_until(lambda: h.bus.of_type("heartbeat")[-1].payload.status == "ok")
            beat: Heartbeat = h.bus.of_type("heartbeat")[-1].payload
            assert beat.service is Source.INGESTER
            assert "2/2 books synced" in (beat.detail or "")

    run(scenario)


def test_skipped_check_when_book_is_resyncing() -> None:
    async def scenario() -> None:
        async with running(verify_interval=3600.0) as h:
            assert h.ingester.ws is not None
            for book in h.ingester.ws.books.values():
                book.mark_unsynced()
            assert await h.ingester.verify_next() is CheckResult.SKIPPED

    run(scenario)
