"""Postgres access for the strategy service.

Every decision is saved before it is published, because the risk engine only
judges intents whose ``decisions`` row it can find.

**One trade request per market at a time.** A market is blocked while

* an order in it is still working;
* the risk engine hasn't answered the last intent yet (for ``answer``), or has
  approved it and no order exists yet (for ``order``);
* a fill isn't in ``positions`` yet, so what is held isn't known.

After a rejection, the same prediction may not ask for the same action again
for ``retry``. :meth:`StrategyStore.save_trade` checks all this again in its own
transaction, so a stale snapshot can't cause a second request.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from common.db.models import (
    BotStateRow,
    DecisionRow,
    EventRow,
    FillRow,
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    OrderRow,
    PositionRow,
    PredictionRow,
    RiskVerdict,
    SeriesRow,
)
from common.enums import Action, DecisionOutcome, MarketStatus, Mode, OrderStatus, Source
from common.events import Decision, Envelope, Intent, Position, Prediction, new_envelope
from strategy.fees import Fees, UnknownFeeError

__all__ = ["MarketState", "Snapshot", "StrategyStore", "Waits"]

_WORKING = (OrderStatus.SUBMITTED, OrderStatus.RESTING)


@dataclass(frozen=True, slots=True)
class Waits:
    """How long each kind of block lasts."""

    answer: timedelta = timedelta(seconds=60)
    order: timedelta = timedelta(minutes=10)
    retry: timedelta = timedelta(minutes=5)


@dataclass(slots=True)
class _Blocks:
    busy: set[str] = field(default_factory=set)
    rejected: set[tuple[UUID, Action]] = field(default_factory=set)


@dataclass(slots=True)
class MarketState:
    is_open: bool
    fees: Fees | None
    position: Position
    busy: bool
    """True while a trade request or order is in progress."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What the service knows about its markets at ``taken_at``."""

    taken_at: datetime
    trading_enabled: bool
    markets: dict[str, MarketState]
    rejected: set[tuple[UUID, Action]]
    """(prediction, action) pairs the risk engine or the exchange refused lately."""


class StrategyStore:
    def __init__(self, engine: AsyncEngine, mode: Mode, waits: Waits | None = None) -> None:
        self._engine = engine
        self.mode = mode
        self._waits = waits or Waits()

    @classmethod
    def from_url(cls, url: str, mode: Mode, waits: Waits | None = None) -> StrategyStore:
        return cls(create_async_engine(url, pool_pre_ping=True), mode, waits)

    async def aclose(self) -> None:
        await self._engine.dispose()

    # ----------------------------------------------------------------- predictions

    async def accept(self, envelope: Envelope[Prediction]) -> bool:
        """Make sure the prediction is stored. False if it may not be traded on:
        its model version isn't live, or its market is unknown."""
        p = envelope.payload
        async with self._engine.begin() as conn:
            v = ModelVersionRow
            status = await conn.scalar(
                select(v.status).where(v.model == p.model, v.version == p.model_version)
            )
            known = await conn.scalar(select(exists().where(MarketRow.ticker == p.market_ticker)))
            if status is not ModelStatus.LIVE or not known:
                return False
            await conn.execute(
                insert(PredictionRow)
                .values(
                    prediction_id=p.prediction_id,
                    mode=self.mode,
                    market_ticker=p.market_ticker,
                    model=p.model,
                    model_version=p.model_version,
                    probability=p.probability,
                    as_of=p.as_of,
                    expires_at=p.expires_at,
                    correlation_id=envelope.correlation_id,
                )
                .on_conflict_do_nothing(index_elements=[PredictionRow.prediction_id])
            )
        return True

    async def latest_predictions(self, now: datetime) -> list[Envelope[Prediction]]:
        """The newest unexpired prediction of a live model for each market."""
        t, v = PredictionRow, ModelVersionRow
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(
                    t.prediction_id,
                    t.market_ticker,
                    t.model,
                    t.model_version,
                    t.probability,
                    t.as_of,
                    t.expires_at,
                    t.correlation_id,
                )
                .join(v, (v.model == t.model) & (v.version == t.model_version))
                .where(t.mode == self.mode, v.status == ModelStatus.LIVE, t.expires_at > now)
                .ext(distinct_on(t.market_ticker))
                .order_by(t.market_ticker, t.as_of.desc(), t.created_at.desc())
            )
            found = []
            for row in rows:
                values = dict(row._mapping)
                correlation_id = values.pop("correlation_id")
                found.append(
                    new_envelope(
                        Prediction(**values),
                        source=Source.ENGINE,
                        mode=self.mode,
                        correlation_id=correlation_id,
                        ts=now,
                    )
                )
        return found

    # ----------------------------------------------------------------- state

    async def snapshot(self, tickers: Collection[str], now: datetime) -> Snapshot:
        async with self._engine.connect() as conn:
            enabled = await conn.scalar(
                select(BotStateRow.trading_enabled).where(BotStateRow.mode == self.mode)
            )
            if not tickers:
                return Snapshot(now, bool(enabled), {}, set())
            # Blocks before positions: a fill booked in between only blocks for longer.
            blocks = await self._blocks(conn, tickers, now)
            positions = await self._positions(conn, tickers)
            m, e, s = MarketRow, EventRow, SeriesRow
            rows = await conn.execute(
                select(
                    m.ticker,
                    m.status,
                    m.close_time,
                    s.raw["fee_type"].label("fee_type"),
                    s.raw["fee_multiplier"].label("fee_multiplier"),
                    s.maker_fee_multiplier,
                    e.raw["fee_type_override"].label("fee_type_override"),
                    e.raw["fee_multiplier_override"].label("fee_multiplier_override"),
                )
                .join(e, e.event_ticker == m.event_ticker)
                .join(s, s.ticker == m.series_ticker)
                .where(m.ticker.in_(tickers))
            )
            markets = {
                row.ticker: MarketState(
                    is_open=row.status is MarketStatus.OPEN and row.close_time > now,
                    fees=_fees(row),
                    position=positions.get(row.ticker) or Position.flat(row.ticker, now),
                    busy=row.ticker in blocks.busy,
                )
                for row in rows
            }
        return Snapshot(now, bool(enabled), markets, blocks.rejected)

    async def _positions(
        self, conn: AsyncConnection, tickers: Collection[str]
    ) -> dict[str, Position]:
        t = PositionRow
        rows = await conn.execute(
            select(
                t.market_ticker,
                t.position,
                t.average_price,
                t.cost_basis,
                t.realized_pnl,
                t.fees_paid,
                t.as_of,
            ).where(t.mode == self.mode, t.market_ticker.in_(tickers))
        )
        return {row.market_ticker: Position(**row._mapping) for row in rows}

    async def _blocks(
        self, conn: AsyncConnection, tickers: Collection[str], now: datetime
    ) -> _Blocks:
        d, o, f, p = DecisionRow, OrderRow, FillRow, PositionRow
        waits = self._waits
        blocks = _Blocks()

        working = select(o.market_ticker).where(
            o.mode == self.mode, o.market_ticker.in_(tickers), o.status.in_(_WORKING)
        )
        unanswered = select(d.market_ticker).where(
            d.mode == self.mode,
            d.market_ticker.in_(tickers),
            d.outcome == DecisionOutcome.TRADE,
            d.risk_verdict.is_(None),
            d.decided_at > now - waits.answer,
        )
        unordered = select(d.market_ticker).where(
            d.mode == self.mode,
            d.market_ticker.in_(tickers),
            d.risk_verdict == RiskVerdict.APPROVED,
            d.risk_decided_at > now - waits.order,
            ~exists().where(o.intent_id == d.intent_id),
        )
        unposted = (
            select(f.market_ticker)
            .outerjoin(p, (p.mode == f.mode) & (p.market_ticker == f.market_ticker))
            .where(
                f.mode == self.mode,
                f.market_ticker.in_(tickers),
                or_(p.as_of.is_(None), f.exchange_ts > p.as_of),
            )
        )
        for query in (working, unanswered, unordered, unposted):
            blocks.busy.update(await conn.scalars(query))

        refused = await conn.execute(
            select(d.prediction_id, d.intent["action"].astext)
            .outerjoin(o, o.intent_id == d.intent_id)
            .where(
                d.mode == self.mode,
                d.market_ticker.in_(tickers),
                d.prediction_id.is_not(None),
                or_(
                    (d.risk_verdict == RiskVerdict.REJECTED)
                    & (d.risk_decided_at > now - waits.retry),
                    (o.status == OrderStatus.REJECTED) & (o.updated_at > now - waits.retry),
                ),
            )
        )
        blocks.rejected.update((pid, Action(action)) for pid, action in refused)
        return blocks

    # ----------------------------------------------------------------- decisions

    async def save_skip(self, decision: Decision, now: datetime, correlation_id: UUID) -> None:
        async with self._engine.begin() as conn:
            await self._insert(conn, decision, None, now, correlation_id)

    async def save_trade(
        self, decision: Decision, intent: Intent, now: datetime, correlation_id: UUID
    ) -> bool:
        """Save a trade decision with its intent. False, and nothing saved, if the
        market turns out to be blocked."""
        async with self._engine.begin() as conn:
            await conn.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(f"strategy:{self.mode}")))
            )
            blocks = await self._blocks(conn, [intent.market_ticker], now)
            if blocks.busy or (intent.prediction_id, intent.action) in blocks.rejected:
                return False
            await self._insert(conn, decision, intent, now, correlation_id)
        return True

    async def _insert(
        self,
        conn: AsyncConnection,
        decision: Decision,
        intent: Intent | None,
        now: datetime,
        correlation_id: UUID,
    ) -> None:
        await conn.execute(
            insert(DecisionRow).values(
                decision_id=decision.decision_id,
                mode=self.mode,
                decided_at=now,
                strategy=decision.strategy,
                market_ticker=decision.market_ticker,
                outcome=decision.outcome,
                reason=decision.reason,
                prediction_id=decision.prediction_id,
                model_probability=decision.model_probability,
                price=decision.price,
                fee=decision.fee,
                edge=decision.edge,
                correlation_id=correlation_id,
                # Left out for skips: an explicit None would be stored as JSON null.
                **(
                    {"intent_id": intent.intent_id, "intent": intent.model_dump(mode="json")}
                    if intent
                    else {}
                ),
            )
        )


def _fees(row: Any) -> Fees | None:
    try:
        return Fees.from_kalshi(
            {"fee_type": row.fee_type, "fee_multiplier": row.fee_multiplier},
            {
                "fee_type_override": row.fee_type_override,
                "fee_multiplier_override": row.fee_multiplier_override,
            },
            row.maker_fee_multiplier,
        )
    except UnknownFeeError:
        return None
