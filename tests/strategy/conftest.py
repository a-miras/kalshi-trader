"""Strategy service fixtures: a seeded database and a runner with a fixed clock."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from common.config import RiskLimits
from common.db.models import (
    Base,
    BotStateRow,
    DecisionRow,
    EventRow,
    FillRow,
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    OrderRow,
    PositionRow,
    RiskVerdict,
    SeriesRow,
)
from common.enums import MarketStatus, Mode, OrderStatus, Source
from common.events import Book, Envelope, Intent, Prediction, PriceLevel, new_envelope
from common.money import Count, Money, Price, Probability
from strategy.fair_value import FairValueParams, FairValueStrategy
from strategy.runner import StrategyRunner
from strategy.store import StrategyStore
from tests.api.conftest import redis_server, redis_url
from tests.db.conftest import Database, db_factory, db_server, empty_db, migrated_db

__all__ = ["db_factory", "db_server", "empty_db", "migrated_db", "redis_server", "redis_url"]

T0 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
A, B = "HIGHNY-A-1", "HIGHNY-A-2"
PARAMS = FairValueParams.from_limits(RiskLimits(), take_edge=Money("0.06"), exit_edge=Money("0.03"))


@dataclass
class World:
    """Two open markets, a live and a shadow model, and trading switched on."""

    db: Database
    now: datetime = T0
    mode: Mode = Mode.PAPER

    def clock(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    # ------------------------------------------------------------- rows

    def add(self, *rows: Base) -> None:
        with Session(self.db.engine) as session:
            session.add_all(rows)
            session.commit()

    def seed(self) -> None:
        at = self.now
        fees = {"fee_type": "quadratic", "fee_multiplier": 1}
        self.add(SeriesRow(ticker="HIGHNY", title="s", raw=fees, fetched_at=at))
        self.add(
            EventRow(
                event_ticker="HIGHNY-A",
                series_ticker="HIGHNY",
                title="e",
                mutually_exclusive=True,
                fetched_at=at,
            )
        )
        self.add(
            *(
                MarketRow(
                    ticker=m,
                    event_ticker="HIGHNY-A",
                    series_ticker="HIGHNY",
                    title=m,
                    status=MarketStatus.OPEN,
                    close_time=at + timedelta(days=1),
                    fetched_at=at,
                )
                for m in (A, B)
            ),
            ModelVersionRow(model="m", version="1", status=ModelStatus.LIVE),
            ModelVersionRow(model="m", version="2", status=ModelStatus.SHADOW),
        )
        self.sql("UPDATE bot_state SET trading_enabled = true")

    def sql(self, statement: str) -> None:
        with self.db.engine.begin() as conn:
            conn.execute(text(statement))

    def position(self, count: str, market: str = A) -> None:
        self.add(
            PositionRow(
                mode=self.mode,
                market_ticker=market,
                position=Count(count),
                average_price=Price("0.50"),
                cost_basis=Money("5"),
                realized_pnl=Money(0),
                fees_paid=Money(0),
                as_of=self.now,
            )
        )

    def verdict(self, intent: Intent, verdict: RiskVerdict) -> None:
        """What the risk engine writes."""
        approved = verdict is RiskVerdict.APPROVED
        with Session(self.db.engine) as session:
            session.execute(
                update(DecisionRow)
                .where(DecisionRow.intent_id == intent.intent_id)
                .values(
                    risk_verdict=verdict,
                    risk_approved_count=intent.count if approved else None,
                    risk_decided_at=self.now,
                )
            )
            session.commit()

    def order(self, intent: Intent, status: OrderStatus) -> uuid.UUID:
        """What the execution service writes."""
        done = status is OrderStatus.EXECUTED
        working = status in (OrderStatus.SUBMITTED, OrderStatus.RESTING)
        order_id = uuid.uuid4()
        self.add(
            OrderRow(
                client_order_id=order_id,
                intent_id=intent.intent_id,
                mode=self.mode,
                market_ticker=intent.market_ticker,
                side=intent.side,
                action=intent.action,
                limit_price=intent.limit_price,
                count=intent.count,
                filled_count=intent.count if done else Count(0),
                remaining_count=intent.count if working else Count(0),
                post_only=intent.post_only,
                status=status,
                correlation_id=uuid.uuid4(),
                updated_at=self.now,
            )
        )
        return order_id

    def fill(self, intent: Intent, order_id: uuid.UUID) -> None:
        self.add(
            FillRow(
                fill_id=str(uuid.uuid4()),
                client_order_id=order_id,
                exchange_order_id="x",
                mode=self.mode,
                market_ticker=intent.market_ticker,
                side=intent.side,
                action=intent.action,
                price=intent.limit_price,
                count=intent.count,
                fee=Money(0),
                is_taker=True,
                exchange_ts=self.now,
                correlation_id=uuid.uuid4(),
            )
        )

    def decisions(self) -> list[DecisionRow]:
        with Session(self.db.engine) as session:
            return list(session.scalars(select(DecisionRow).order_by(DecisionRow.decided_at)))

    def set_trading(self, enabled: bool) -> None:
        with Session(self.db.engine) as session:
            session.execute(update(BotStateRow).values(trading_enabled=enabled))
            session.commit()

    # ------------------------------------------------------------- events

    def prediction(
        self, probability: str = "0.60", market: str = A, version: str = "1", minutes: int = 60
    ) -> Envelope[Prediction]:
        return new_envelope(
            Prediction(
                prediction_id=uuid.uuid4(),
                market_ticker=market,
                model="m",
                model_version=version,
                probability=Probability(probability),
                as_of=self.now,
                expires_at=self.now + timedelta(minutes=minutes),
            ),
            source=Source.ENGINE,
            mode=self.mode,
            ts=self.now,
        )

    def book(self, bid: str = "0.42", ask: str = "0.45", market: str = A) -> Book:
        size = Count(100)
        return Book(
            market_ticker=market,
            seq=1,
            yes_bids=(PriceLevel(price=Price(bid), count=size),),
            no_bids=(PriceLevel(price=Price(ask).complement(), count=size),),
            received_ts=self.now,
        )

    # ------------------------------------------------------------- runner

    def runner(self, store: StrategyStore) -> StrategyRunner:
        return StrategyRunner(
            strategies=lambda fees: [FairValueStrategy(fees, PARAMS)],
            store=store,
            max_book_age=RiskLimits().max_book_age,
            clock=self.clock,
        )

    def with_runner[T](self, action: Callable[[StrategyRunner], Awaitable[T]]) -> T:
        """Run ``action`` with a fresh runner, as after a restart."""

        async def scenario() -> T:
            store = StrategyStore.from_url(self.db.async_url, self.mode)
            try:
                return await action(self.runner(store))
            finally:
                await store.aclose()

        return asyncio.run(scenario())


def intents(events: list[Envelope[Any]]) -> list[Intent]:
    return [e.payload for e in events if isinstance(e.payload, Intent)]


def reasons(events: list[Envelope[Any]]) -> list[str]:
    """Reason codes of the decisions published."""
    return [e.payload.reason.split(":")[0] for e in events if e.type == "decision"]


@pytest.fixture
def world(migrated_db: Database) -> World:
    w = World(migrated_db)
    w.seed()
    return w
