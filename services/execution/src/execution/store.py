"""Postgres access for the execution service.

The database is the record and events are only news of it: every change commits
before its event is published. An order's row exists before the order is sent, so
after a crash there is always something to look it up by. Fills and the order's
``filled_count`` change in one transaction, which the risk engine relies on.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Select, select, update
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from common.db.models import (
    AuditLogRow,
    BotStateRow,
    DecisionRow,
    EventRow,
    FillRow,
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    OrderRow,
    PredictionRow,
    RiskVerdict,
    SeriesRow,
)
from common.enums import Action, MarketStatus, Mode, OrderStatus
from common.events import Envelope, Fill, Intent, IntentApproved, OrderUpdate, Payload
from common.fees import Fees, UnknownFeeError
from common.money import Count
from execution.orders import (
    UNCONFIRMED,
    WORKING,
    NewFill,
    Order,
    Report,
    client_order_id_for,
    next_status,
)

__all__ = ["ExecutionStore", "Submitted", "Working"]

ACTOR = "execution"
_CLOSED_MARKET = (MarketStatus.CLOSED, MarketStatus.DETERMINED, MarketStatus.SETTLED)


@dataclass(frozen=True, slots=True)
class Submitted:
    """The order for an approval. ``is_new`` means this call created it, so it may be sent."""

    order: Order
    is_new: bool
    event: OrderUpdate


@dataclass(frozen=True, slots=True)
class Working:
    order: Order
    cancel_reason: str | None
    """Why it should be canceled, if it should."""


class ExecutionStore:
    def __init__(self, engine: AsyncEngine, mode: Mode) -> None:
        self._engine = engine
        self.mode = mode

    @classmethod
    def from_url(cls, url: str, mode: Mode) -> ExecutionStore:
        return cls(create_async_engine(url, pool_pre_ping=True), mode)

    async def aclose(self) -> None:
        await self._engine.dispose()

    # ----------------------------------------------------------------- kill switch

    async def trading_enabled(self) -> bool:
        """No row means off."""
        async with self._engine.connect() as conn:
            return await self._enabled(conn)

    async def _enabled(self, conn: AsyncConnection) -> bool:
        t = BotStateRow
        return bool(await conn.scalar(select(t.trading_enabled).where(t.mode == self.mode)))

    async def stop_trading(self, reason: str, now: datetime) -> None:
        """Trip the kill switch. It stays off until someone resumes it."""
        values = {
            "mode": self.mode,
            "trading_enabled": False,
            "updated_by": ACTOR,
            "updated_at": now,
            "reason": reason,
            "tripped_at": now,
        }
        upsert = insert(BotStateRow).values(values)
        async with self._engine.begin() as conn:
            await conn.execute(
                upsert.on_conflict_do_update(
                    index_elements=[BotStateRow.mode],
                    set_={k: upsert.excluded[k] for k in values if k != "mode"},
                )
            )
            await conn.execute(
                insert(AuditLogRow).values(
                    ts=now,
                    actor=ACTOR,
                    action="kill_switch.trip",
                    target="bot_state",
                    mode=self.mode,
                    details={"trading_enabled": False, "reason": reason},
                    correlation_id=uuid4(),
                )
            )

    # ----------------------------------------------------------------- new orders

    async def submit(
        self, envelope: Envelope[IntentApproved], now: datetime, max_age: timedelta
    ) -> Submitted | None:
        """Save the order for an approval: ``submitted`` if it may be sent, else
        ``rejected`` with the reason. None if the approval has no saved decision."""
        intent = envelope.payload.intent
        async with self._engine.begin() as conn:
            t = DecisionRow
            decision = (
                await conn.execute(
                    select(t.intent, t.risk_verdict, t.risk_approved_count)
                    .where(t.intent_id == intent.intent_id, t.mode == self.mode)
                    .with_for_update()
                )
            ).one_or_none()
            if decision is None:
                return None
            existing = (
                await conn.execute(self._orders().where(OrderRow.intent_id == intent.intent_id))
            ).one_or_none()
            if existing is not None:
                order = _order(existing)
                return Submitted(order, False, _update(order, existing.reason, None))
            if (
                decision.risk_verdict is not RiskVerdict.APPROVED
                or decision.risk_approved_count != envelope.payload.approved_count
                or Intent.model_validate_json(json.dumps(decision.intent)) != intent
            ):
                reason: str | None = "the approval differs from the saved decision"
            elif now - envelope.ts > max_age:
                reason = "the approval is too old"
            elif not await self._enabled(conn):
                reason = "trading is off"
            else:
                reason = await self._stale(conn, intent, now)
            count = envelope.payload.approved_count
            status = OrderStatus.SUBMITTED if reason is None else OrderStatus.REJECTED
            order_id = client_order_id_for(intent.intent_id)
            await conn.execute(
                insert(OrderRow).values(
                    client_order_id=order_id,
                    intent_id=intent.intent_id,
                    mode=self.mode,
                    market_ticker=intent.market_ticker,
                    side=intent.side,
                    action=intent.action,
                    limit_price=intent.limit_price,
                    count=count,
                    filled_count=Count.zero(),
                    remaining_count=count if reason is None else Count.zero(),
                    post_only=intent.post_only,
                    status=status,
                    reason=reason,
                    correlation_id=envelope.correlation_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            row = (
                await conn.execute(self._orders().where(OrderRow.client_order_id == order_id))
            ).one()
            order = _order(row)
        return Submitted(order, reason is None, _update(order, reason, None))

    async def _stale(self, conn: AsyncConnection, intent: Intent, now: datetime) -> str | None:
        m = MarketRow
        market = (
            await conn.execute(
                select(m.status, m.close_time).where(m.ticker == intent.market_ticker)
            )
        ).one_or_none()
        if market is None or market.status is not MarketStatus.OPEN or market.close_time <= now:
            return "the market is not open"
        if intent.action is Action.BUY and intent.prediction_id is not None:
            newest = await self._newest_predictions(conn, [intent.market_ticker], now)
            return _forecast_problem(intent.prediction_id, newest.get(intent.market_ticker))
        return None

    # ----------------------------------------------------------------- results

    async def apply(self, report: Report, now: datetime) -> tuple[UUID, list[Payload]]:
        """Save what the venue reported. Returns the order's correlation id and the
        events for what changed."""
        async with self._engine.begin() as conn:
            t = OrderRow
            row = (
                await conn.execute(
                    self._orders()
                    .where(t.client_order_id == report.client_order_id)
                    .with_for_update(of=t)
                )
            ).one_or_none()
            if row is None:
                raise LookupError(f"no order {report.client_order_id}")
            order = _order(row)
            if order.status is OrderStatus.REJECTED and not _is_unconfirmed(row.reason):
                return order.correlation_id, []
            exchange_id = order.exchange_order_id or report.exchange_order_id
            new = await self._add_fills(conn, order, report.fills, exchange_id, now)
            filled = order.filled
            for fill in new:
                filled += fill.count
            status = next_status(
                order.status,
                report.status,
                count=order.count,
                filled=filled,
                venue_filled=filled if report.filled is None else Count(report.filled),
            )
            if (
                not new
                and status is order.status
                and (exchange_id == order.exchange_order_id or status not in WORKING)
            ):
                return order.correlation_id, []
            changed = replace(order, status=status, filled=filled, exchange_order_id=exchange_id)
            # Only a finished order has a reason: why it didn't fill in full.
            finished = status in (OrderStatus.CANCELED, OrderStatus.REJECTED)
            reason = (report.reason or row.reason) if finished else None
            event = _update(changed, reason, report.ts)
            await conn.execute(
                update(t)
                .where(t.client_order_id == order.client_order_id)
                .values(
                    status=status,
                    exchange_order_id=exchange_id,
                    filled_count=filled,
                    remaining_count=event.remaining_count,
                    reason=reason,
                    exchange_ts=report.ts or t.exchange_ts,
                    updated_at=now,
                )
            )
        fills = [_fill_event(changed, fill, exchange_id or "") for fill in new]
        return order.correlation_id, [event, *fills]

    async def _add_fills(
        self,
        conn: AsyncConnection,
        order: Order,
        fills: Collection[NewFill],
        exchange_id: str | None,
        now: datetime,
    ) -> list[NewFill]:
        """Insert the fills not saved yet, and return those."""
        if not fills:
            return []
        if exchange_id is None:
            raise ValueError("a fill needs the exchange's order id")
        inserted = await conn.scalars(
            insert(FillRow)
            .values(
                [
                    {
                        "fill_id": f.fill_id,
                        "client_order_id": order.client_order_id,
                        "exchange_order_id": exchange_id,
                        "mode": self.mode,
                        "market_ticker": order.market_ticker,
                        "side": order.side,
                        "action": order.action,
                        "price": f.price,
                        "count": f.count,
                        "fee": f.fee,
                        "is_taker": f.is_taker,
                        "exchange_ts": f.ts,
                        "correlation_id": order.correlation_id,
                        "received_ts": now,
                    }
                    for f in fills
                ]
            )
            .on_conflict_do_nothing(index_elements=[FillRow.fill_id])
            .returning(FillRow.fill_id)
        )
        ids = set(inserted)
        return [f for f in fills if f.fill_id in ids]

    # ----------------------------------------------------------------- follow

    async def working(self, now: datetime) -> list[Working]:
        """Every unfinished order, and why it should be canceled if it should."""
        async with self._engine.connect() as conn:
            enabled = await self._enabled(conn)
            rows = (
                await conn.execute(
                    self._orders(
                        MarketRow.status.label("market_status"),
                        MarketRow.close_time,
                        DecisionRow.prediction_id,
                        DecisionRow.intent["prediction_id"].astext.label("intent_prediction"),
                    )
                    .join(DecisionRow, DecisionRow.intent_id == OrderRow.intent_id)
                    .where(OrderRow.mode == self.mode, OrderRow.status.in_(WORKING))
                    .order_by(OrderRow.created_at)
                )
            ).all()
            newest = await self._newest_predictions(conn, {row.market_ticker for row in rows}, now)
        found = []
        for row in rows:
            prediction = row.prediction_id or (
                UUID(row.intent_prediction) if row.intent_prediction else None
            )
            reason = None
            if not enabled:
                reason = "trading is off"
            elif row.market_status in _CLOSED_MARKET or row.close_time <= now:
                reason = "the market closed"
            elif row.action is Action.BUY and prediction is not None:
                reason = _forecast_problem(prediction, newest.get(row.market_ticker))
            found.append(Working(_order(row), reason))
        return found

    async def _newest_predictions(
        self, conn: AsyncConnection, tickers: Collection[str], now: datetime
    ) -> dict[str, UUID]:
        """The prediction the strategy goes by in each market: the newest unexpired one
        of a live model."""
        if not tickers:
            return {}
        t, v = PredictionRow, ModelVersionRow
        rows = await conn.execute(
            select(t.market_ticker, t.prediction_id)
            .join(v, (v.model == t.model) & (v.version == t.model_version))
            .where(
                t.mode == self.mode,
                t.market_ticker.in_(tickers),
                v.status == ModelStatus.LIVE,
                t.expires_at > now,
            )
            .ext(distinct_on(t.market_ticker))
            .order_by(t.market_ticker, t.as_of.desc(), t.created_at.desc())
        )
        return {row.market_ticker: row.prediction_id for row in rows}

    async def closed(self, ids: Collection[UUID]) -> list[Order]:
        """Those of ``ids`` that are finished as far as we know."""
        if not ids:
            return []
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                self._orders().where(
                    OrderRow.mode == self.mode,
                    OrderRow.client_order_id.in_(ids),
                    OrderRow.status.not_in(WORKING),
                )
            )
            return [_order(row) for row in rows]

    async def unconfirmed(self, since: datetime) -> list[Order]:
        """Orders we gave up looking for after ``since``."""
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                self._orders().where(
                    OrderRow.mode == self.mode,
                    OrderRow.status == OrderStatus.REJECTED,
                    OrderRow.reason.startswith(UNCONFIRMED),
                    OrderRow.updated_at > since,
                )
            )
            return [_order(row) for row in rows]

    def _orders(self, *extra: Any) -> Select[Any]:
        """Orders with what's needed to work out their market's fees."""
        o, m, e, s = OrderRow, MarketRow, EventRow, SeriesRow
        columns: list[Any] = [
            o.client_order_id,
            o.intent_id,
            o.market_ticker,
            o.side,
            o.action,
            o.limit_price,
            o.count.label("order_count"),
            o.filled_count,
            o.post_only,
            o.status,
            o.reason,
            o.exchange_order_id,
            o.created_at,
            o.correlation_id,
            s.maker_fee_multiplier,
            s.raw["fee_type"].label("fee_type"),
            s.raw["fee_multiplier"].label("fee_multiplier"),
            e.raw["fee_type_override"].label("fee_type_override"),
            e.raw["fee_multiplier_override"].label("fee_multiplier_override"),
        ]
        return (
            select(*columns, *extra)
            .join(m, m.ticker == o.market_ticker)
            .join(e, e.event_ticker == m.event_ticker)
            .join(s, s.ticker == m.series_ticker)
        )


def _forecast_problem(ours: UUID, newest: UUID | None) -> str | None:
    if newest == ours:
        return None
    return "the forecast expired" if newest is None else "a newer forecast replaced it"


def _is_unconfirmed(reason: str | None) -> bool:
    return reason is not None and reason.startswith(UNCONFIRMED)


def _order(row: Any) -> Order:
    try:
        fees = Fees.from_kalshi(
            {"fee_type": row.fee_type, "fee_multiplier": row.fee_multiplier},
            {
                "fee_type_override": row.fee_type_override,
                "fee_multiplier_override": row.fee_multiplier_override,
            },
            row.maker_fee_multiplier,
        )
    except UnknownFeeError:
        fees = None
    return Order(
        client_order_id=row.client_order_id,
        intent_id=row.intent_id,
        market_ticker=row.market_ticker,
        side=row.side,
        action=row.action,
        limit_price=row.limit_price,
        count=row.order_count,
        filled=row.filled_count,
        post_only=row.post_only,
        status=row.status,
        exchange_order_id=row.exchange_order_id,
        created_at=row.created_at,
        correlation_id=row.correlation_id,
        fees=fees,
    )


def _update(order: Order, reason: str | None, ts: datetime | None) -> OrderUpdate:
    return OrderUpdate(
        client_order_id=order.client_order_id,
        exchange_order_id=order.exchange_order_id,
        intent_id=order.intent_id,
        market_ticker=order.market_ticker,
        side=order.side,
        action=order.action,
        limit_price=order.limit_price,
        count=order.count,
        filled_count=order.filled,
        remaining_count=(order.count - order.filled if order.status in WORKING else Count.zero()),
        status=order.status,
        reason=reason,
        exchange_ts=ts,
    )


def _fill_event(order: Order, fill: NewFill, exchange_id: str) -> Fill:
    return Fill(
        fill_id=fill.fill_id,
        client_order_id=order.client_order_id,
        exchange_order_id=exchange_id,
        market_ticker=order.market_ticker,
        side=order.side,
        action=order.action,
        price=fill.price,
        count=fill.count,
        fee=fill.fee,
        is_taker=fill.is_taker,
        exchange_ts=fill.ts,
    )
