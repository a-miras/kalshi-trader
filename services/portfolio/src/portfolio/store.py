"""Postgres access for the portfolio service.

Every refresh is one transaction that holds the risk engine's lock for the mode.
The risk engine reads positions and then the fills newer than them. Without the lock,
a position updated between those two reads would hide a fill from its exposure.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from common.db.models import (
    AuditLogRow,
    FillRow,
    MarketRow,
    OrderbookSnapshotRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    SettlementRow,
)
from common.db.types import CountType
from common.enums import KalshiEnv, MarketStatus, Mode
from common.events import Position
from common.money import Count, Money, Price
from portfolio.checks import OrderFills
from portfolio.ledger import MarketLedger, Result, Totals, Trade

__all__ = ["DayFigures", "MarketFacts", "PortfolioStore", "PortfolioTx", "Quote"]

ACTOR = "portfolio"
STARTING_CASH = "portfolio.starting_cash"


@dataclass(frozen=True, slots=True)
class MarketFacts:
    status: MarketStatus
    close_time: datetime


@dataclass(frozen=True, slots=True)
class Quote:
    """The best bids of one order book. None means nobody is bidding on that side."""

    yes_bid: Price | None
    no_bid: Price | None


@dataclass(frozen=True, slots=True)
class DayFigures:
    """One saved ``pnl_daily`` row."""

    starting_equity: Money
    equity: Money
    peak_equity: Money


class PortfolioStore:
    def __init__(self, engine: AsyncEngine, mode: Mode, source: KalshiEnv) -> None:
        self._engine = engine
        self.mode = mode
        self.source = source
        """The exchange our prices come from."""

    @classmethod
    def from_url(cls, url: str, mode: Mode, source: KalshiEnv) -> PortfolioStore:
        return cls(create_async_engine(url, pool_pre_ping=True), mode, source)

    async def aclose(self) -> None:
        await self._engine.dispose()

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[PortfolioTx]:
        """One transaction, while the risk engine isn't judging anything."""
        async with self._engine.begin() as conn:
            lock = func.pg_advisory_xact_lock(func.hashtext(f"risk:{self.mode}"))
            await conn.execute(select(lock))
            yield PortfolioTx(conn, self.mode, self.source)


class PortfolioTx:
    def __init__(self, conn: AsyncConnection, mode: Mode, source: KalshiEnv) -> None:
        self._conn = conn
        self.mode = mode
        self._source = source

    # ----------------------------------------------------------------- read

    async def trades(self) -> dict[str, Trade]:
        """Every fill of this mode, by fill id."""
        t = FillRow
        rows = await self._conn.execute(
            select(
                t.fill_id, t.market_ticker, t.side, t.action, t.price, t.count, t.fee, t.exchange_ts
            ).where(t.mode == self.mode)
        )
        return {row.fill_id: Trade.of(*row) for row in rows}

    async def results(self) -> dict[str, Result]:
        t = SettlementRow
        rows = await self._conn.execute(
            select(t.market_ticker, t.result, t.settled_at).where(t.mode == self.mode)
        )
        return {ticker: Result(side, at) for ticker, side, at in rows}

    async def markets(self, tickers: Collection[str]) -> dict[str, MarketFacts]:
        if not tickers:
            return {}
        t = MarketRow
        rows = await self._conn.execute(
            select(t.ticker, t.status, t.close_time).where(t.ticker.in_(tickers))
        )
        return {ticker: MarketFacts(status, close) for ticker, status, close in rows}

    async def last_quote(self, ticker: str, before: datetime) -> Quote | None:
        """The newest recorded order book before ``before`` that wasn't empty."""
        t = OrderbookSnapshotRow
        row = (
            await self._conn.execute(
                select(t.best_yes_bid, t.best_no_bid)
                .where(
                    t.market_ticker == ticker,
                    t.received_ts < before,
                    t.kalshi_env == self._source,
                    or_(t.best_yes_bid.is_not(None), t.best_no_bid.is_not(None)),
                )
                .order_by(t.received_ts.desc())
                .limit(1)
            )
        ).one_or_none()
        return None if row is None else Quote(*row)

    async def order_fills(self) -> list[OrderFills]:
        """Read in one statement: execution saves both sides in one transaction."""
        o, f = OrderRow, FillRow
        saved = func.coalesce(func.sum(f.count), literal(Count.zero(), CountType()))
        rows = await self._conn.execute(
            select(o.client_order_id, o.filled_count, saved)
            .outerjoin(f, f.client_order_id == o.client_order_id)
            .where(o.mode == self.mode)
            .group_by(o.client_order_id)
        )
        return [OrderFills(str(i), filled.value, total.value) for i, filled, total in rows]

    async def exchange_orders(self) -> set[str]:
        """Kalshi's ids of our orders."""
        t = OrderRow
        return set(
            await self._conn.scalars(
                select(t.exchange_order_id).where(
                    t.mode == self.mode, t.exchange_order_id.is_not(None)
                )
            )
        )

    # ----------------------------------------------------------------- starting cash

    async def starting_cash(self) -> Money | None:
        t = AuditLogRow
        amount = await self._conn.scalar(
            select(t.details["amount"].astext)
            .where(t.mode == self.mode, t.actor == ACTOR, t.action == STARTING_CASH)
            .order_by(t.id)
            .limit(1)
        )
        return None if amount is None else Money(amount)

    async def record_starting_cash(self, amount: Money, now: datetime) -> None:
        await self._conn.execute(
            insert(AuditLogRow).values(
                ts=now,
                actor=ACTOR,
                action=STARTING_CASH,
                target="pnl_daily",
                mode=self.mode,
                details={"amount": amount.to_kalshi()},
            )
        )

    # ----------------------------------------------------------------- write

    async def save_positions(self, ledgers: Mapping[str, MarketLedger]) -> list[Position]:
        """Save one row per market ever traded. Returns those that changed."""
        t = PositionRow
        rows = await self._conn.execute(
            select(
                t.market_ticker,
                t.position,
                t.average_price,
                t.cost_basis,
                t.realized_pnl,
                t.fees_paid,
                t.as_of,
            ).where(t.mode == self.mode)
        )
        saved = {row.market_ticker: Position(**row._mapping) for row in rows}
        changed = []
        for market, ledger in ledgers.items():
            assert ledger.last_trade is not None
            position = Position(
                market_ticker=market,
                position=ledger.position,
                average_price=ledger.average_price,
                cost_basis=ledger.cost_basis,
                realized_pnl=Money.quantize(ledger.realized),
                fees_paid=Money.quantize(ledger.fees),
                as_of=ledger.last_trade,
            )
            if saved.get(market) != position:
                changed.append(position)
                await self._upsert(t, dict(position), ("mode", "market_ticker"))
        return changed

    async def save_settlements(
        self, ledgers: Mapping[str, MarketLedger], results: Mapping[str, Result]
    ) -> None:
        for market, result in results.items():
            ledger = ledgers.get(market)
            if ledger is None or ledger.settled is None:
                continue
            await self._upsert(
                SettlementRow,
                {
                    "market_ticker": market,
                    "result": result.side,
                    "settled_at": result.settled_at,
                    "yes_count": ledger.settled.yes,
                    "no_count": ledger.settled.no,
                    "revenue": ledger.settled.payout,
                    "fees": Money.quantize(ledger.fees),
                    "realized_pnl": Money.quantize(ledger.realized),
                },
                ("mode", "market_ticker"),
            )

    async def save_day(
        self, day: date, starting_cash: Money, totals: Totals, now: datetime
    ) -> DayFigures:
        """Save today's figures: whatever the earlier days don't account for already.

        So the days always add up to the account's totals, and a day starts exactly
        where the last one ended, however long the service was off in between.
        """
        t = PnlDailyRow
        realized, unrealized, fees, trades, peak = (
            await self._conn.execute(
                select(
                    func.sum(t.realized_pnl),
                    func.sum(t.unrealized_pnl),
                    func.sum(t.fees),
                    func.coalesce(func.sum(t.trade_count), 0),
                    func.max(t.peak_equity),
                ).where(t.mode == self.mode, t.day < day)
            )
        ).one()
        future = await self._conn.scalar(
            select(func.max(t.day)).where(t.mode == self.mode, t.day > day)
        )
        if future is not None:
            raise RuntimeError(f"figures for {future} exist already; is the clock wrong?")
        today = await self._conn.scalar(
            select(t.peak_equity).where(t.mode == self.mode, t.day == day)
        )
        zero = Money.zero()
        before = Totals(realized or zero, unrealized or zero, fees or zero, int(trades))
        figures = DayFigures(
            starting_equity=starting_cash + before.change,
            equity=starting_cash + totals.change,
            peak_equity=max(
                m
                for m in (starting_cash, peak, today, starting_cash + totals.change)
                if m is not None
            ),
        )
        await self._upsert(
            t,
            {
                "day": day,
                "starting_equity": figures.starting_equity,
                "ending_equity": figures.equity,
                "peak_equity": figures.peak_equity,
                "realized_pnl": totals.realized - before.realized,
                "unrealized_pnl": totals.unrealized - before.unrealized,
                "fees": totals.fees - before.fees,
                "trade_count": totals.trades - before.trades,
                "updated_at": now,
            },
            ("mode", "day"),
        )
        return figures

    async def _upsert(self, table: Any, values: dict[str, Any], keys: tuple[str, ...]) -> None:
        statement = insert(table).values(mode=self.mode, **values)
        await self._conn.execute(
            statement.on_conflict_do_update(
                index_elements=list(keys),
                set_={k: statement.excluded[k] for k in values if k not in keys},
            )
        )
