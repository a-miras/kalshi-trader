"""Portfolio test fixtures: fills on a real database, and a tracker with a fixed clock."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from common.db.models import (
    Base,
    FillRow,
    OrderbookSnapshotRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    SettlementRow,
)
from common.enums import Action, KalshiEnv, Mode, OrderStatus, Side, SnapshotOrigin
from common.events import Book, Envelope, PriceLevel
from common.money import Count, Money, Price
from portfolio.config import PortfolioSettings
from portfolio.store import PortfolioStore
from portfolio.tracker import Tracker
from tests.api.conftest import redis_server, redis_url
from tests.db.conftest import Database, db_factory, db_server, empty_db, migrated_db
from tests.fake_kalshi.rest import FakeKalshiRest
from tests.risk.conftest import A1
from tests.risk.conftest import World as RiskWorld

__all__ = ["db_factory", "db_server", "empty_db", "migrated_db", "redis_server", "redis_url"]


@dataclass
class World(RiskWorld):
    """The risk engine's world without its made-up account value, plus Kalshi."""

    kalshi: FakeKalshiRest = field(default_factory=FakeKalshiRest)
    config: PortfolioSettings = field(default_factory=PortfolioSettings)

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    def fill(
        self,
        price: str,
        count: str,
        *,
        side: Side = Side.YES,
        action: Action = Action.BUY,
        fee: str = "0",
        market: str = A1,
    ) -> str:
        """A finished order and its one fill, a second from now, as execution saves them."""
        self.advance(seconds=1)
        intent = self.intent(market, side=side, action=action, limit_price=Price(price))
        order_id = self.order(
            intent.payload, count=count, filled=count, status=OrderStatus.EXECUTED
        )
        n = len(self.rows(FillRow)) + 1
        with Session(self.db.engine) as session:
            order = session.get(OrderRow, order_id)
            assert order is not None
            order.exchange_order_id = f"ord-{n}"
            session.commit()
        self.add(
            FillRow(
                fill_id=f"fill-{n}",
                client_order_id=order_id,
                exchange_order_id=f"ord-{n}",
                mode=self.mode,
                market_ticker=market,
                side=side,
                action=action,
                price=Price(price),
                count=Count(count),
                fee=Money(fee),
                is_taker=True,
                exchange_ts=self.now,
                correlation_id=uuid.uuid4(),
            )
        )
        up = (side is Side.YES) == (action is Action.BUY)
        yes = Price(price) if side is Side.YES else Price(price).complement()
        self.kalshi.fills.append(
            {
                "fill_id": f"fill-{n}",
                "order_id": f"ord-{n}",
                "ticker": market,
                "outcome_side": "yes" if up else "no",
                "book_side": "bid" if up else "ask",
                "count_fp": count,
                "yes_price_dollars": str(yes),
                "is_taker": True,
                "fee_cost": fee,
                "created_time": self.now.isoformat(),
            }
        )
        return f"fill-{n}"

    def snapshot(
        self, yes_bid: str | None, no_bid: str | None, env: KalshiEnv = KalshiEnv.DEMO
    ) -> None:
        """An order book the ingester recorded now."""
        self.add(
            OrderbookSnapshotRow(
                market_ticker=A1,
                received_ts=self.now,
                seq=1,
                yes_bids=[],
                no_bids=[],
                best_yes_bid=Price(yes_bid) if yes_bid else None,
                best_no_bid=Price(no_bid) if no_bid else None,
                origin=SnapshotOrigin.TIMER,
                kalshi_env=env,
            )
        )

    def quote(self, yes_bid: str | None, no_bid: str | None, market: str = A1) -> Book:
        def levels(price: str | None) -> tuple[PriceLevel, ...]:
            return (PriceLevel(price=Price(price), count=Count(100)),) if price else ()

        return Book(
            market_ticker=market,
            seq=1,
            yes_bids=levels(yes_bid),
            no_bids=levels(no_bid),
            received_ts=self.now,
        )

    def finalize(self, result: str, market: str = A1, value: str | None = None) -> None:
        self.kalshi.markets[market] = {
            "status": "finalized",
            "result": result,
            "settlement_ts": self.now.isoformat(),
            "settlement_value_dollars": value or ("1.0000" if result == "yes" else "0.0000"),
        }

    # ------------------------------------------------------------- tracker

    def with_tracker[T](self, action: Callable[[Tracker], Awaitable[T]]) -> T:
        """Run ``action`` with a fresh tracker, as after a restart."""

        async def scenario() -> T:
            store = PortfolioStore.from_url(self.db.async_url, self.mode, KalshiEnv.DEMO)
            try:
                async with self.kalshi.client(max_retries=0) as client:
                    tracker = Tracker(
                        store=store,
                        config=self.config,
                        results=client,
                        account=None if self.mode is Mode.PAPER else client,
                        clock=self.clock,
                    )
                    return await action(tracker)
            finally:
                await store.aclose()

        return asyncio.run(scenario())

    def track(self, *books: Book) -> list[Envelope[Any]]:
        """What the service does when it starts: refresh, check, refresh."""

        async def once(tracker: Tracker) -> list[Envelope[Any]]:
            for book in books:
                tracker.note_book(book)
            return [
                *await tracker.refresh(),
                *await tracker.check(),
                *await tracker.refresh(),
            ]

        return self.with_tracker(once)

    # ------------------------------------------------------------- results

    def rows[R: Base](self, table: type[R]) -> list[R]:
        with Session(self.db.engine) as session:
            return list(session.scalars(select(table)))

    def held(self, market: str = A1) -> PositionRow:
        [row] = [r for r in self.rows(PositionRow) if r.market_ticker == market]
        return row

    def today(self) -> PnlDailyRow:
        [row] = [r for r in self.rows(PnlDailyRow) if r.day == self.now.date()]
        return row

    def settlement(self) -> SettlementRow:
        [row] = self.rows(SettlementRow)
        return row


@pytest.fixture
def world(migrated_db: Database) -> World:
    w = World(migrated_db)
    w.seed()
    w.sql("DELETE FROM pnl_daily")
    return w


@pytest.fixture
def demo(migrated_db: Database) -> World:
    w = World(migrated_db, mode=Mode.DEMO)
    w.seed()
    w.sql("DELETE FROM pnl_daily")
    return w
