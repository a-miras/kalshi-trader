"""The ingester's PostgresStore against a migrated database (WP1.1)."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from common.book_history import BookDelta, BookSnapshot
from common.db.models import (
    EventRow,
    MarketRow,
    OrderbookDeltaRow,
    OrderbookSnapshotRow,
    PublicTradeRow,
    SeriesRow,
)
from common.enums import KalshiEnv, MarketStatus, Side, SnapshotOrigin
from common.events import Book, MarketStatusChanged, PriceLevel, PublicTrade
from common.money import Count, Price
from ingester.catalog import sync_catalog
from ingester.store import PostgresStore
from tests.db.conftest import Database
from tests.fake_kalshi.catalog import CLOSED, EVENT, SERIES, T1, T2, catalog
from tests.fake_kalshi.rest import FakeKalshiRest

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


def _trade(trade_id: str, count: str = "1.50") -> PublicTrade:
    return PublicTrade(
        market_ticker=T1,
        trade_id=trade_id,
        yes_price=Price("0.42"),
        count=Count(count),
        taker_side=Side.YES,
        exchange_ts=NOW,
    )


async def _seed(db: Database) -> PostgresStore:
    series, events = catalog()
    store = PostgresStore.from_url(db.async_url, KalshiEnv.PROD)
    async with FakeKalshiRest(series=series, events=events).client() as rest:
        await sync_catalog(rest, store, [SERIES], NOW)
    return store


def test_catalog_upsert_is_idempotent_and_updates(migrated_db: Database) -> None:
    async def scenario() -> None:
        store = await _seed(migrated_db)
        series, events = catalog()
        events[0]["title"] = "Renamed"
        events[0]["markets"][0]["status"] = "closed"
        async with FakeKalshiRest(series=series, events=events).client() as rest:
            await sync_catalog(rest, store, [SERIES], NOW + timedelta(minutes=10))
        await store.aclose()

    asyncio.run(scenario())
    with Session(migrated_db.engine) as session:
        assert session.scalars(select(SeriesRow.ticker)).all() == [SERIES]
        event = session.get_one(EventRow, EVENT)
        assert event.title == "Renamed" and event.fetched_at == NOW + timedelta(minutes=10)
        markets = {m.ticker: m for m in session.scalars(select(MarketRow))}
        assert set(markets) == {T1, T2, CLOSED}
        assert markets[T1].status is MarketStatus.CLOSED
        assert markets[CLOSED].result is Side.NO
        assert markets[T1].raw["some_new_field"] == {"kept": True}


def test_books_trades_and_status_are_stored(migrated_db: Database) -> None:
    book = Book(
        market_ticker=T1,
        seq=3,
        yes_bids=(PriceLevel(price=Price("0.42"), count=Count("10.50")),),
        no_bids=(PriceLevel(price=Price("0.55"), count=Count(5)),),
        received_ts=NOW,
    )
    change = BookDelta(
        market_ticker=T1,
        received_ts=NOW + timedelta(seconds=1),
        seq=4,
        side=Side.NO,
        price=Price("0.55"),
        delta=Decimal("-1.25"),
        clock=99,
        exchange_ts=NOW,
    )

    async def scenario() -> None:
        store = await _seed(migrated_db)
        snapshot = BookSnapshot(book, SnapshotOrigin.EXCHANGE)
        for _ in range(2):  # the repeat is ignored
            await store.save_history([snapshot], [change])
        await store.save_history([], [])
        first = await store.save_trades([_trade("t-1"), _trade("t-1"), _trade("t-2", "3")])
        assert [t.trade_id for t in first] == ["t-1", "t-2"]
        again = await store.save_trades([_trade("t-2", "3"), _trade("t-3")])
        assert [t.trade_id for t in again] == ["t-3"]
        assert await store.save_trades([]) == []
        changed = MarketStatusChanged(
            market_ticker=T2, status=MarketStatus.DETERMINED, result=Side.YES
        )
        assert await store.save_status(changed)
        unknown = MarketStatusChanged(market_ticker="NOPE", status=MarketStatus.OPEN)
        assert not await store.save_status(unknown)
        await store.aclose()

    asyncio.run(scenario())
    with Session(migrated_db.engine) as session:
        snapshot = session.scalars(select(OrderbookSnapshotRow)).one()
        assert snapshot.yes_bids == [{"price": "0.4200", "count": "10.50"}]
        assert snapshot.best_yes_ask == Price("0.45")
        assert (snapshot.origin, snapshot.kalshi_env) == (SnapshotOrigin.EXCHANGE, KalshiEnv.PROD)
        delta = session.scalars(select(OrderbookDeltaRow)).one()
        assert (delta.side, delta.price, delta.delta) == (Side.NO, Price("0.55"), Decimal("-1.25"))
        assert (delta.clock, delta.exchange_ts, delta.kalshi_env) == (99, NOW, KalshiEnv.PROD)
        assert set(session.scalars(select(PublicTradeRow.kalshi_env))) == {KalshiEnv.PROD}
        trades = session.scalars(select(PublicTradeRow).order_by(PublicTradeRow.trade_id)).all()
        assert [(t.trade_id, t.count) for t in trades] == [
            ("t-1", Count("1.50")),
            ("t-2", Count(3)),
            ("t-3", Count("1.50")),
        ]
        market = session.get_one(MarketRow, T2)
        assert (market.status, market.result) == (MarketStatus.DETERMINED, Side.YES)


def test_compressed_history_reads_back_and_survives_a_downgrade(migrated_db: Database) -> None:
    """Old chunks are compressed (ADR 0009). They must stay readable, accept late
    rows, and not block a downgrade."""

    def snapshot(seq: int) -> BookSnapshot:
        levels = (PriceLevel(price=Price("0.42"), count=Count(seq)),)
        at = NOW + timedelta(seconds=seq)
        book = Book(market_ticker=T1, seq=seq, yes_bids=levels, no_bids=(), received_ts=at)
        return BookSnapshot(book, SnapshotOrigin.TIMER)

    def delta(seq: int) -> BookDelta:
        at = NOW + timedelta(seconds=seq)
        return BookDelta(T1, at, seq, Side.YES, Price("0.42"), Decimal("1.00"))

    async def save(seqs: range) -> None:
        store = PostgresStore.from_url(migrated_db.async_url, KalshiEnv.PROD)
        await store.save_history([snapshot(s) for s in seqs], [delta(s) for s in seqs])
        await store.aclose()

    asyncio.run(_seed_and_close(migrated_db))
    asyncio.run(save(range(1, 1200)))
    with migrated_db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for table in ("orderbook_snapshots", "orderbook_deltas"):
            compressed = conn.execute(
                text(f"SELECT count(compress_chunk(c)) FROM show_chunks('{table}') AS c")
            ).scalar_one()
            assert compressed == 1
    asyncio.run(save(range(1190, 1210)))  # 10 repeats, 10 new
    with Session(migrated_db.engine) as session:
        for row in (OrderbookSnapshotRow, OrderbookDeltaRow):
            seqs = session.scalars(select(row.seq).order_by(row.received_ts)).all()
            assert seqs == list(range(1, 1210))

    migrated_db.downgrade("0002")
    with migrated_db.engine.connect() as conn:
        left = conn.execute(text("SELECT count(*) FROM orderbook_snapshots")).scalar_one()
        assert left == 1209


async def _seed_and_close(db: Database) -> None:
    await (await _seed(db)).aclose()
