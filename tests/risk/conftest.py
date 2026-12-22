"""Risk engine test fixtures: a seeded database and an engine with a fixed clock."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from common.config import RiskLimits
from common.db.models import (
    AuditLogRow,
    Base,
    BotStateRow,
    DecisionRow,
    EventRow,
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    PredictionRow,
    SeriesRow,
)
from common.enums import Action, DecisionOutcome, MarketStatus, Mode, OrderStatus, Side, Source
from common.events import Book, Envelope, Intent, new_envelope
from common.money import Count, Money, Price, Probability
from risk.config import load_risk_settings
from risk.service import RiskEngine
from risk.store import RiskStore
from tests.api.conftest import redis_server, redis_url
from tests.db.conftest import Database, db_factory, db_server, empty_db, migrated_db

__all__ = ["db_factory", "db_server", "empty_db", "migrated_db", "redis_server", "redis_url"]

T0 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
A1, A2, B1, C1 = "HIGHNY-A-1", "HIGHNY-A-2", "HIGHNY-B-1", "CPI-C-1"
"""Two markets in one event, one in another event, one in another category."""
FREE = {"fee_type": "quadratic", "fee_multiplier": 1}


@dataclass
class World:
    """A database with four open markets, $1000 and trading switched on."""

    db: Database
    now: datetime = T0
    mode: Mode = Mode.PAPER
    prediction_id: uuid.UUID = field(default_factory=uuid.uuid4)

    def clock(self) -> datetime:
        return self.now

    # ------------------------------------------------------------- rows

    def add(self, *rows: Base) -> None:
        with Session(self.db.engine) as session:
            session.add_all(rows)
            session.commit()

    def seed(self) -> None:
        at = self.now
        for series, category, events in (
            ("HIGHNY", "Weather", {"HIGHNY-A": (A1, A2), "HIGHNY-B": (B1,)}),
            ("CPI", "Economics", {"CPI-C": (C1,)}),
        ):
            self.add(
                SeriesRow(ticker=series, title=series, category=category, raw=FREE, fetched_at=at)
            )
            for event, markets in events.items():
                self.add(
                    EventRow(
                        event_ticker=event,
                        series_ticker=series,
                        title=event,
                        mutually_exclusive=True,
                        fetched_at=at,
                    )
                )
                self.add(
                    *(
                        MarketRow(
                            ticker=m,
                            event_ticker=event,
                            series_ticker=series,
                            title=m,
                            status=MarketStatus.OPEN,
                            close_time=at + timedelta(days=30),
                            fetched_at=at,
                        )
                        for m in markets
                    )
                )
        self.add(ModelVersionRow(model="m", version="1", status=ModelStatus.LIVE))
        self.prediction_id = self.predict(A1)
        self.pnl("1000")
        self.set_trading(True)

    def predict(self, market: str, probability: str = "0.70") -> uuid.UUID:
        prediction_id = uuid.uuid4()
        self.add(
            PredictionRow(
                prediction_id=prediction_id,
                mode=self.mode,
                market_ticker=market,
                model="m",
                model_version="1",
                probability=Probability(probability),
                as_of=self.now,
                expires_at=self.now + timedelta(days=30),
                correlation_id=uuid.uuid4(),
            )
        )
        return prediction_id

    def pnl(self, equity: str, *, start: str = "1000", peak: str = "1000") -> None:
        """Today's portfolio figures, as the portfolio service would write them."""
        with Session(self.db.engine) as session:
            session.merge(
                PnlDailyRow(
                    mode=self.mode,
                    day=self.now.date(),
                    starting_equity=Money(start),
                    ending_equity=Money(equity),
                    peak_equity=Money(peak),
                    realized_pnl=Money(0),
                    unrealized_pnl=Money(0),
                    fees=Money(0),
                    trade_count=0,
                    updated_at=self.now,
                )
            )
            session.commit()

    def set_trading(self, enabled: bool, by: str = "dashboard") -> None:
        """What the API does when someone uses the kill switch."""
        with Session(self.db.engine) as session:
            session.execute(
                update(BotStateRow)
                .where(BotStateRow.mode == self.mode)
                .values(trading_enabled=enabled, updated_by=by, updated_at=self.now)
            )
            session.commit()

    def position(self, market: str, count: str, cost: str) -> None:
        self.add(
            PositionRow(
                mode=self.mode,
                market_ticker=market,
                position=Count(count),
                average_price=Price("0.50"),
                cost_basis=Money(cost),
                realized_pnl=Money(0),
                fees_paid=Money(0),
                as_of=self.now,
            )
        )

    def order(
        self,
        i: Intent,
        *,
        count: str,
        filled: str = "0",
        status: OrderStatus = OrderStatus.RESTING,
    ) -> uuid.UUID:
        """The order the execution service would create for an approved intent."""
        order_id = uuid.uuid4()
        working = status in (OrderStatus.SUBMITTED, OrderStatus.RESTING)
        self.add(
            OrderRow(
                client_order_id=order_id,
                intent_id=i.intent_id,
                mode=self.mode,
                market_ticker=i.market_ticker,
                side=i.side,
                action=i.action,
                limit_price=i.limit_price,
                count=Count(count),
                filled_count=Count(filled),
                remaining_count=Count(count) - Count(filled) if working else Count(0),
                post_only=i.post_only,
                status=status,
                correlation_id=uuid.uuid4(),
            )
        )
        return order_id

    # ------------------------------------------------------------- intents

    def intent(self, market: str = A1, *, saved: bool = True, **changes: Any) -> Envelope[Intent]:
        """A strategy's intent, with its decision row: buy 5 YES at 50c."""
        values: dict[str, Any] = {
            "intent_id": uuid.uuid4(),
            "strategy": "fair_value",
            "market_ticker": market,
            "side": Side.YES,
            "action": Action.BUY,
            "limit_price": Price("0.50"),
            "count": Count(5),
            "post_only": True,
            "prediction_id": self.prediction_id if market == A1 else self.predict(market),
            "expected_edge": Money("0.20"),
            "reason": "test",
        }
        payload = Intent.model_validate(values | changes)
        envelope = new_envelope(payload, source=Source.STRATEGY, mode=self.mode, ts=self.now)
        if saved:
            self.save(payload, envelope.correlation_id)
        return envelope

    def save(self, payload: Intent, correlation_id: uuid.UUID) -> None:
        self.add(
            DecisionRow(
                decision_id=uuid.uuid4(),
                mode=self.mode,
                decided_at=self.now,
                strategy=payload.strategy,
                market_ticker=payload.market_ticker,
                outcome=DecisionOutcome.TRADE,
                reason=payload.reason,
                intent_id=payload.intent_id,
                intent=payload.model_dump(mode="json"),
                correlation_id=correlation_id,
            )
        )

    # ------------------------------------------------------------- engine

    def with_engine[T](
        self, action: Callable[[RiskEngine], Awaitable[T]], *, books: bool = True, **limits: Any
    ) -> T:
        """Run ``action`` with a fresh engine, as after a restart."""

        async def scenario() -> T:
            store = RiskStore.from_url(self.db.async_url)
            engine = RiskEngine(
                store=store,
                limits=RiskLimits(**limits),
                config=load_risk_settings(env_file=None),
                mode=self.mode,
                clock=self.clock,
            )
            if books:
                for market in (A1, A2, B1, C1):
                    engine.note_book(self.book(market))
            try:
                return await action(engine)
            finally:
                await store.aclose()

        return asyncio.run(scenario())

    def book(self, market: str) -> Book:
        return Book(market_ticker=market, seq=1, yes_bids=(), no_bids=(), received_ts=self.now)

    def decide(self, envelope: Envelope[Intent], **kwargs: Any) -> list[Envelope[Any]]:
        return self.with_engine(lambda e: e.decide(envelope), **kwargs)

    def check(self) -> list[Envelope[Any]]:
        return self.with_engine(lambda e: e.check_limits())[0]

    # ------------------------------------------------------------- results

    def bot(self) -> BotStateRow:
        with Session(self.db.engine) as session:
            row = session.get(BotStateRow, self.mode)
            assert row is not None
            return row

    def decision(self, i: Intent) -> DecisionRow:
        with Session(self.db.engine) as session:
            return session.scalars(
                select(DecisionRow).where(DecisionRow.intent_id == i.intent_id)
            ).one()

    def audit(self) -> list[AuditLogRow]:
        with Session(self.db.engine) as session:
            return list(session.scalars(select(AuditLogRow).order_by(AuditLogRow.id)))

    def sql(self, statement: str) -> None:
        with self.db.engine.begin() as conn:
            conn.execute(text(statement))


@pytest.fixture
def world(migrated_db: Database) -> World:
    w = World(migrated_db)
    w.seed()
    return w
