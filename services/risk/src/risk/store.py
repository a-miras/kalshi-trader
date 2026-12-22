"""Postgres access for the risk engine.

Each decision is one transaction (:meth:`RiskStore.begin`). It takes an advisory
lock per mode, so two decisions can never both use the same room under a limit,
even if two engines run by mistake. The verdict is saved in that transaction,
and approvals already saved count toward the limits of the next intent.

**What counts as exposure** (contract cost, without fees):

* open positions, at cost;
* buy orders still working, for their unfilled contracts;
* approvals that have no order yet, for ``reservation``;
* buy fills newer than the position row they belong to.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from common.db.models import (
    AuditLogRow,
    BotStateRow,
    DecisionRow,
    EventRow,
    FillRow,
    MarketRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    PredictionRow,
    RiskVerdict,
    SeriesRow,
)
from common.enums import Action, Mode, OrderStatus, Side
from common.events import Intent
from common.money import Count, Money
from risk.fees import FeeRates, UnknownFeeError
from risk.rules import Bankroll, Exposure, MarketInfo, PredictionInfo, Verdict

__all__ = [
    "ACTOR",
    "Baseline",
    "BotStatus",
    "Holdings",
    "RiskStore",
    "RiskTx",
    "StoredDecision",
]

ACTOR = "risk"
TRIP = "kill_switch.trip"
RESUME = "kill_switch.resume"
BASELINE = "risk.drawdown_baseline"
_ZERO = Decimal(0)
_WORKING = (OrderStatus.SUBMITTED, OrderStatus.RESTING)


@dataclass(frozen=True, slots=True)
class BotStatus:
    trading_enabled: bool
    updated_by: str | None = None
    tripped_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StoredDecision:
    """The strategy's decision row for an intent, and our verdict if already given."""

    intent: Intent
    verdict: RiskVerdict | None
    approved_count: int | None
    reasons: tuple[str, ...]
    decided_at: datetime | None


@dataclass(frozen=True, slots=True)
class Baseline:
    """Where drawdown is measured from after a manual restart."""

    equity: Money
    all_time_peak: Money


@dataclass(frozen=True, slots=True)
class Holdings:
    exposure: Exposure
    committed_count: Decimal
    sellable_count: Decimal


@dataclass(slots=True)
class _Line:
    """One position, order, approval or fill."""

    market: str
    side: Side
    bought: Decimal = _ZERO
    cost: Decimal = _ZERO
    sold: Decimal = _ZERO
    settled: bool = False
    """True for a position: only those contracts can be sold."""


class RiskStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @classmethod
    def from_url(cls, url: str) -> RiskStore:
        return cls(create_async_engine(url, pool_pre_ping=True))

    async def aclose(self) -> None:
        await self._engine.dispose()

    @asynccontextmanager
    async def begin(self, mode: Mode) -> AsyncIterator[RiskTx]:
        """One transaction, alone for this mode. Commits on success, else rolls back."""
        async with self._engine.begin() as conn:
            await conn.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"risk:{mode}"))))
            yield RiskTx(conn, mode)


class RiskTx:
    """Reads and writes inside one decision transaction."""

    def __init__(self, conn: AsyncConnection, mode: Mode) -> None:
        self._conn = conn
        self.mode = mode

    # ----------------------------------------------------------------- kill switch

    async def bot_status(self) -> BotStatus:
        """The kill switch, locked until commit. No row means off."""
        t = BotStateRow
        row = (
            await self._conn.execute(
                select(t.trading_enabled, t.updated_by, t.tripped_at)
                .where(t.mode == self.mode)
                .with_for_update()
            )
        ).one_or_none()
        return BotStatus(False) if row is None else BotStatus(*row)

    async def set_trading(
        self,
        enabled: bool,
        *,
        reason: str,
        now: datetime,
        correlation_id: UUID,
        actor: str = ACTOR,
        limit: str | None = None,
    ) -> None:
        """Flip the kill switch and write the audit log entry."""
        values: dict[str, Any] = {
            "mode": self.mode,
            "trading_enabled": enabled,
            "updated_by": actor,
            "updated_at": now,
        }
        if not enabled:
            values |= {"reason": reason, "tripped_at": now}
        upsert = insert(BotStateRow).values(values)
        await self._conn.execute(
            upsert.on_conflict_do_update(
                index_elements=[BotStateRow.mode],
                set_={k: upsert.excluded[k] for k in values if k != "mode"},
            )
        )
        details = {"trading_enabled": enabled, "reason": reason}
        if limit is not None:
            details["limit"] = limit
        await self._audit(RESUME if enabled else TRIP, details, now, correlation_id, actor)

    async def last_trip_limit(self) -> str | None:
        """The limit behind the engine's latest trip; None if a new drawdown baseline
        was recorded since, or it never tripped."""
        t = AuditLogRow
        row = (
            await self._conn.execute(
                select(t.action, t.details)
                .where(t.mode == self.mode, t.actor == ACTOR, t.action.in_((TRIP, BASELINE)))
                .order_by(t.id.desc())
                .limit(1)
            )
        ).one_or_none()
        if row is None or row.action != TRIP:
            return None
        limit = row.details.get("limit")
        return limit if isinstance(limit, str) else None

    async def baseline(self) -> Baseline | None:
        t = AuditLogRow
        details = await self._conn.scalar(
            select(t.details)
            .where(t.mode == self.mode, t.actor == ACTOR, t.action == BASELINE)
            .order_by(t.id.desc())
            .limit(1)
        )
        if details is None:
            return None
        return Baseline(Money(details["equity"]), Money(details["all_time_peak"]))

    async def set_baseline(self, value: Baseline, now: datetime, correlation_id: UUID) -> None:
        details = {
            "equity": value.equity.to_kalshi(),
            "all_time_peak": value.all_time_peak.to_kalshi(),
        }
        await self._audit(BASELINE, details, now, correlation_id, ACTOR)

    async def _audit(
        self,
        action: str,
        details: dict[str, Any],
        now: datetime,
        correlation_id: UUID,
        actor: str,
    ) -> None:
        await self._conn.execute(
            insert(AuditLogRow).values(
                ts=now,
                actor=actor,
                action=action,
                target="bot_state",
                mode=self.mode,
                details=details,
                correlation_id=correlation_id,
            )
        )

    # ----------------------------------------------------------------- decisions

    async def decision(self, intent_id: UUID) -> StoredDecision | None:
        t = DecisionRow
        row = (
            await self._conn.execute(
                select(
                    t.intent,
                    t.risk_verdict,
                    t.risk_approved_count,
                    t.risk_reasons,
                    t.risk_decided_at,
                )
                .where(t.intent_id == intent_id, t.mode == self.mode)
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            return None
        count = row.risk_approved_count
        return StoredDecision(
            intent=_intent(row.intent),
            verdict=row.risk_verdict,
            approved_count=None if count is None else count.floor(),
            reasons=tuple(str(r) for r in row.risk_reasons or ()),
            decided_at=row.risk_decided_at,
        )

    async def record_verdict(self, intent_id: UUID, verdict: Verdict, now: datetime) -> None:
        """Save the verdict. ``risk_reasons`` holds the failed checks, or for an
        approval what reduced it."""
        t = DecisionRow
        result = await self._conn.execute(
            update(t)
            .where(t.intent_id == intent_id, t.mode == self.mode, t.risk_verdict.is_(None))
            .values(
                risk_verdict=RiskVerdict.APPROVED if verdict.approved else RiskVerdict.REJECTED,
                risk_approved_count=Count(verdict.count) if verdict.approved else None,
                risk_reasons=list(verdict.notes if verdict.approved else verdict.reasons),
                risk_decided_at=now,
            )
        )
        if result.rowcount != 1:
            raise RuntimeError("the verdict was not saved")

    async def recent_approvals(self, since: datetime) -> int:
        t = DecisionRow
        return int(
            await self._conn.scalar(
                select(func.count()).where(
                    t.mode == self.mode,
                    t.risk_verdict == RiskVerdict.APPROVED,
                    t.risk_decided_at > since,
                )
            )
            or 0
        )

    # ----------------------------------------------------------------- state

    async def market(self, ticker: str) -> MarketInfo | None:
        m, e, s = MarketRow, EventRow, SeriesRow
        row = (
            await self._conn.execute(
                select(
                    m.event_ticker,
                    func.coalesce(m.category, e.category, s.category).label("category"),
                    m.status,
                    m.close_time,
                    s.maker_fee_multiplier,
                    s.raw,
                )
                .join(e, e.event_ticker == m.event_ticker)
                .join(s, s.ticker == m.series_ticker)
                .where(m.ticker == ticker)
            )
        ).one_or_none()
        if row is None:
            return None
        fees: FeeRates | None
        try:
            fees = FeeRates.for_series(row.maker_fee_multiplier, row.raw)
        except UnknownFeeError:
            fees = None
        return MarketInfo(
            ticker=ticker,
            event_ticker=row.event_ticker,
            category=row.category,
            status=row.status,
            close_time=row.close_time,
            fees=fees,
        )

    async def prediction(self, prediction_id: UUID | None) -> PredictionInfo | None:
        if prediction_id is None:
            return None
        t = PredictionRow
        row = (
            await self._conn.execute(
                select(t.market_ticker, t.probability, t.as_of, t.expires_at).where(
                    t.prediction_id == prediction_id, t.mode == self.mode
                )
            )
        ).one_or_none()
        return None if row is None else PredictionInfo(*row)

    async def bankroll(self) -> Bankroll | None:
        """The newest ``pnl_daily`` row, with its all-time peak."""
        t = PnlDailyRow
        row = (
            await self._conn.execute(
                select(t.day, t.starting_equity, t.ending_equity, t.peak_equity, t.updated_at)
                .where(t.mode == self.mode)
                .order_by(t.day.desc())
                .limit(1)
            )
        ).one_or_none()
        return None if row is None else Bankroll(*row)

    async def holdings(self, market: MarketInfo, side: Side, reserved_since: datetime) -> Holdings:
        """Exposure around ``market``, and contracts of ``side`` held there."""
        lines = [
            *await self._positions(),
            *await self._orders(),
            *await self._reservations(reserved_since),
            *await self._unposted_fills(),
        ]
        places = await self._places({line.market for line in lines})
        in_market = in_event = in_category = total = _ZERO
        committed = sellable = _ZERO
        for line in lines:
            event, category = places[line.market]
            total += line.cost
            if line.market == market.ticker:
                in_market += line.cost
                if line.side is side:
                    committed += line.bought
                    sellable += (line.bought if line.settled else _ZERO) - line.sold
            if event == market.event_ticker:
                in_event += line.cost
            # A holding without a category could belong to any of them.
            if category is None or category == market.category:
                in_category += line.cost
        return Holdings(
            Exposure(market=in_market, event=in_event, category=in_category, total=total),
            committed_count=committed,
            sellable_count=sellable,
        )

    async def _positions(self) -> list[_Line]:
        t = PositionRow
        rows = await self._conn.execute(
            select(t.market_ticker, t.position, t.cost_basis).where(
                t.mode == self.mode, t.position != Count(0)
            )
        )
        lines = []
        for ticker, position, cost in rows:
            if cost.is_negative() or cost.is_zero():
                raise ValueError(f"position in {ticker} has no cost basis")
            side = Side.YES if position.is_positive() else Side.NO
            lines.append(
                _Line(ticker, side, bought=abs(position).value, cost=cost.amount, settled=True)
            )
        return lines

    async def _orders(self) -> list[_Line]:
        t = OrderRow
        rows = await self._conn.execute(
            select(t.market_ticker, t.side, t.action, t.limit_price, t.count, t.filled_count).where(
                t.mode == self.mode, t.status.in_(_WORKING)
            )
        )
        return [
            _line(ticker, side, action, price.dollars, (count - filled).value)
            for ticker, side, action, price, count, filled in rows
        ]

    async def _reservations(self, since: datetime) -> list[_Line]:
        t = DecisionRow
        rows = await self._conn.execute(
            select(t.intent, t.risk_approved_count).where(
                t.mode == self.mode,
                t.risk_verdict == RiskVerdict.APPROVED,
                t.risk_decided_at > since,
                ~exists().where(OrderRow.intent_id == t.intent_id),
            )
        )
        lines = []
        for raw, count in rows:
            i = _intent(raw)
            lines.append(
                _line(i.market_ticker, i.side, i.action, i.limit_price.dollars, count.value)
            )
        return lines

    async def _unposted_fills(self) -> list[_Line]:
        """Fills the portfolio service hasn't added to a position yet."""
        f, p = FillRow, PositionRow
        rows = await self._conn.execute(
            select(f.market_ticker, f.side, f.action, f.price, f.count)
            .outerjoin(p, (p.mode == f.mode) & (p.market_ticker == f.market_ticker))
            .where(f.mode == self.mode, or_(p.as_of.is_(None), f.exchange_ts > p.as_of))
        )
        return [
            _line(ticker, side, action, price.dollars, count.value)
            for ticker, side, action, price, count in rows
        ]

    async def _places(self, tickers: set[str]) -> dict[str, tuple[str, str | None]]:
        """``(event, category)`` of each market."""
        if not tickers:
            return {}
        m, e, s = MarketRow, EventRow, SeriesRow
        rows = await self._conn.execute(
            select(m.ticker, m.event_ticker, func.coalesce(m.category, e.category, s.category))
            .join(e, e.event_ticker == m.event_ticker)
            .join(s, s.ticker == m.series_ticker)
            .where(m.ticker.in_(tickers))
        )
        return {ticker: (event, category) for ticker, event, category in rows}


def _line(market: str, side: Side, action: Action, price: Decimal, count: Decimal) -> _Line:
    if action is Action.SELL:
        return _Line(market, side, sold=count)
    return _Line(market, side, bought=count, cost=price * count)


def _intent(raw: Any) -> Intent:
    return Intent.model_validate_json(json.dumps(raw))
