"""Execution test fixtures: approvals from the real risk engine, on a real database."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from common.config import RiskLimits
from common.db.models import FillRow, OrderRow
from common.enums import Mode, Side
from common.events import Book, Envelope, IntentApproved, PriceLevel, PublicTrade
from common.money import Count, Price
from execution.config import ExecutionSettings, load_execution_settings
from execution.kalshi import KalshiVenue
from execution.manager import OrderManager
from execution.orders import Venue
from execution.paper import PaperExchange, PaperVenue
from execution.store import ExecutionStore
from tests.api.conftest import redis_server, redis_url
from tests.db.conftest import Database, db_factory, db_server, empty_db, migrated_db
from tests.fake_kalshi.rest import FakeKalshiRest
from tests.risk.conftest import A1
from tests.risk.conftest import World as RiskWorld

__all__ = ["db_factory", "db_server", "empty_db", "migrated_db", "redis_server", "redis_url"]


@dataclass
class World(RiskWorld):
    """The risk engine's world, plus somewhere to send orders."""

    paper: PaperExchange = field(default_factory=lambda: PaperExchange(RiskLimits().max_book_age))
    kalshi: FakeKalshiRest = field(default_factory=FakeKalshiRest)
    config: ExecutionSettings = field(default_factory=lambda: load_execution_settings(None))

    def __post_init__(self) -> None:
        self.kalshi.clock = self.clock

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def approval(self, market: str = A1, **changes: Any) -> Envelope[IntentApproved]:
        """An intent the risk engine approved: by default, rest a bid for 5 YES at 50c."""
        [answer] = self.decide(self.intent(market, **changes))
        assert isinstance(answer.payload, IntentApproved), answer.payload
        return answer

    def with_manager[T](self, action: Callable[[OrderManager], Awaitable[T]]) -> T:
        """Run ``action`` with a fresh manager, as after a restart."""

        async def scenario() -> T:
            store = ExecutionStore.from_url(self.db.async_url, self.mode)
            try:
                async with self.kalshi.client(max_retries=0) as client:
                    venue: Venue = PaperVenue(self.paper, self.clock)
                    if self.mode is not Mode.PAPER:
                        venue = KalshiVenue(
                            client, group_contracts_limit=self.config.group_contracts_limit
                        )
                    manager = OrderManager(
                        store=store, venue=venue, config=self.config, clock=self.clock
                    )
                    return await action(manager)
            finally:
                await store.aclose()

        return asyncio.run(scenario())

    def place(self, envelope: Envelope[IntentApproved]) -> list[Envelope[Any]]:
        return self.with_manager(lambda m: m.approve(envelope))

    def monitor(self) -> list[Envelope[Any]]:
        async def check(manager: OrderManager) -> list[Envelope[Any]]:
            events, problem = await manager.monitor()
            assert problem is None
            return events

        return self.with_manager(check)

    # ------------------------------------------------------------- market data

    def quote(self, bid: str = "0.49", ask: str = "0.55", market: str = A1) -> Book:
        size = Count(100)
        book = Book(
            market_ticker=market,
            seq=1,
            yes_bids=(PriceLevel(price=Price(bid), count=size),),
            no_bids=(PriceLevel(price=Price(ask).complement(), count=size),),
            received_ts=self.now,
        )
        self.paper.on_book(book)
        return book

    def trade(self, price: str, count: str, trade_id: str = "t1") -> PublicTrade:
        """Someone sells YES at ``price``, one second from now."""
        self.advance(1)
        return PublicTrade(
            market_ticker=A1,
            trade_id=trade_id,
            yes_price=Price(price),
            count=Count(count),
            taker_side=Side.NO,
            exchange_ts=self.now,
        )

    # ------------------------------------------------------------- results

    def orders(self) -> list[OrderRow]:
        with Session(self.db.engine) as session:
            return list(session.scalars(select(OrderRow).order_by(OrderRow.created_at)))

    def the_order(self) -> OrderRow:
        [order] = self.orders()
        return order

    def fills(self) -> list[FillRow]:
        with Session(self.db.engine) as session:
            return list(session.scalars(select(FillRow).order_by(FillRow.exchange_ts)))


def types(events: Iterable[Envelope[Any]]) -> list[str]:
    return [e.type for e in events]


@pytest.fixture
def world(migrated_db: Database) -> World:
    w = World(migrated_db)
    w.seed()
    w.quote()
    return w


@pytest.fixture
def demo(migrated_db: Database) -> World:
    """The same world on the (fake) demo exchange."""
    w = World(migrated_db, mode=Mode.DEMO)
    w.seed()
    return w
