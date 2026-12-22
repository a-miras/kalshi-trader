"""Where the ingester writes: a :class:`MarketDataStore` protocol, a Postgres
implementation, and an in-memory one for tests.

Catalog rows are plain dicts keyed by column name (see :mod:`ingester.catalog`),
so the same values go to SQLAlchemy and to the in-memory store.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import Table, func, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from common.book_history import BookDelta, BookSnapshot
from common.db import metadata
from common.db.models import MarketRow
from common.enums import KalshiEnv
from common.events import MarketStatusChanged, PublicTrade

__all__ = ["InMemoryStore", "MarketDataStore", "PostgresStore"]

Values = Mapping[str, Any]


class MarketDataStore(Protocol):
    """Persistence used by the ingester. Every write is idempotent."""

    async def upsert_catalog(
        self, series: Sequence[Values], events: Sequence[Values], markets: Sequence[Values]
    ) -> None:
        """Insert or update series, events and markets (in that order: foreign keys)."""
        ...

    async def save_history(
        self, snapshots: Sequence[BookSnapshot], deltas: Sequence[BookDelta]
    ) -> None:
        """Store book snapshots and changes, all or nothing. Repeats are ignored."""
        ...

    async def save_trades(self, trades: Sequence[PublicTrade]) -> list[PublicTrade]:
        """Store public trades; return only the ones not stored before."""
        ...

    async def save_status(self, change: MarketStatusChanged) -> bool:
        """Update a market's status and result. False if the market is unknown."""
        ...


def _snapshot_values(snapshot: BookSnapshot, env: KalshiEnv) -> dict[str, Any]:
    book = snapshot.book
    data = book.model_dump(mode="json")
    return {
        "market_ticker": book.market_ticker,
        "received_ts": book.received_ts,
        "seq": book.seq,
        "exchange_ts": book.exchange_ts,
        "yes_bids": data["yes_bids"],
        "no_bids": data["no_bids"],
        "best_yes_bid": book.best_yes_bid(),
        "best_yes_ask": book.best_yes_ask(),
        "best_no_bid": book.best_no_bid(),
        "best_no_ask": book.best_no_ask(),
        "origin": snapshot.origin,
        "kalshi_env": env,
    }


def _delta_values(delta: BookDelta, env: KalshiEnv) -> dict[str, Any]:
    return {
        "market_ticker": delta.market_ticker,
        "received_ts": delta.received_ts,
        "seq": delta.seq,
        "exchange_ts": delta.exchange_ts,
        "clock": delta.clock,
        "side": delta.side,
        "price": delta.price,
        "delta": delta.delta,
        "kalshi_env": env,
    }


def _trade_values(trade: PublicTrade, env: KalshiEnv) -> dict[str, Any]:
    return {
        "trade_id": trade.trade_id,
        "exchange_ts": trade.exchange_ts,
        "market_ticker": trade.market_ticker,
        "yes_price": trade.yes_price,
        "count": trade.count,
        "taker_side": trade.taker_side,
        "kalshi_env": env,
    }


class PostgresStore:
    """Writes to the database with SQLAlchemy Core (asyncpg).

    ``env`` is the exchange the data comes from; market data rows are labelled with it.
    """

    def __init__(self, engine: AsyncEngine, env: KalshiEnv) -> None:
        self._engine = engine
        self._env = env

    @classmethod
    def from_url(cls, url: str, env: KalshiEnv) -> PostgresStore:
        return cls(create_async_engine(url, pool_pre_ping=True), env)

    async def aclose(self) -> None:
        await self._engine.dispose()

    async def upsert_catalog(
        self, series: Sequence[Values], events: Sequence[Values], markets: Sequence[Values]
    ) -> None:
        async with self._engine.begin() as conn:
            for name, rows in (("series", series), ("events", events), ("markets", markets)):
                if rows:
                    await conn.execute(_upsert(metadata.tables[name], rows))

    async def save_history(
        self, snapshots: Sequence[BookSnapshot], deltas: Sequence[BookDelta]
    ) -> None:
        batches = (
            ("orderbook_snapshots", [_snapshot_values(s, self._env) for s in snapshots]),
            ("orderbook_deltas", [_delta_values(d, self._env) for d in deltas]),
        )
        async with self._engine.begin() as conn:
            for name, rows in batches:
                if rows:
                    statement = insert(metadata.tables[name]).on_conflict_do_nothing()
                    await conn.execute(statement, rows)

    async def save_trades(self, trades: Sequence[PublicTrade]) -> list[PublicTrade]:
        trades = _unique(trades)
        if not trades:
            return []
        table = metadata.tables["trades_public"]
        statement = (
            insert(table)
            .values([_trade_values(t, self._env) for t in trades])
            .on_conflict_do_nothing()
            .returning(table.c.trade_id, table.c.exchange_ts)
        )
        async with self._engine.begin() as conn:
            inserted = {(row.trade_id, row.exchange_ts) for row in await conn.execute(statement)}
        return [t for t in trades if (t.trade_id, t.exchange_ts) in inserted]

    async def save_status(self, change: MarketStatusChanged) -> bool:
        statement = (
            update(MarketRow)
            .where(MarketRow.ticker == change.market_ticker)
            .values(status=change.status, result=change.result, updated_at=func.now())
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(statement)
        return bool(result.rowcount)


def _unique(trades: Sequence[PublicTrade]) -> list[PublicTrade]:
    """Drop repeats of the same trade within one batch, keeping the first."""
    return list({(t.trade_id, t.exchange_ts): t for t in reversed(trades)}.values())[::-1]


def _upsert(table: Table, rows: Sequence[Values]) -> Any:
    statement = insert(table).values([dict(r) for r in rows])
    keys = {c.name for c in table.primary_key.columns}
    columns = {name for row in rows for name in row} - keys
    changes: dict[str, Any] = {name: statement.excluded[name] for name in sorted(columns)}
    if "updated_at" in table.c:
        changes["updated_at"] = func.now()
    return statement.on_conflict_do_update(index_elements=sorted(keys), set_=changes)


class InMemoryStore:
    """A dict-backed :class:`MarketDataStore` for tests."""

    def __init__(self) -> None:
        self.series: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, Any]] = {}
        self.markets: dict[str, dict[str, Any]] = {}
        self.snapshots: list[BookSnapshot] = []
        self.deltas: list[BookDelta] = []
        self.trades: dict[tuple[str, datetime], PublicTrade] = {}
        self.status_changes: list[MarketStatusChanged] = []

    async def upsert_catalog(
        self, series: Sequence[Values], events: Sequence[Values], markets: Sequence[Values]
    ) -> None:
        for target, rows, key in (
            (self.series, series, "ticker"),
            (self.events, events, "event_ticker"),
            (self.markets, markets, "ticker"),
        ):
            for row in rows:
                target[row[key]] = {**target.get(row[key], {}), **row}

    async def save_history(
        self, snapshots: Sequence[BookSnapshot], deltas: Sequence[BookDelta]
    ) -> None:
        self.snapshots.extend(snapshots)
        self.deltas.extend(deltas)

    async def save_trades(self, trades: Sequence[PublicTrade]) -> list[PublicTrade]:
        new = [t for t in _unique(trades) if (t.trade_id, t.exchange_ts) not in self.trades]
        for trade in new:
            self.trades[(trade.trade_id, trade.exchange_ts)] = trade
        return new

    async def save_status(self, change: MarketStatusChanged) -> bool:
        market = self.markets.get(change.market_ticker)
        if market is None:
            return False
        market.update(status=change.status, result=change.result)
        self.status_changes.append(change)
        return True
