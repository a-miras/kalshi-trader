"""Read-only REST endpoints for the core tables.

Lists are newest first and paged with ``before`` (a timestamp: return rows
strictly older than it) and ``limit``. Trading tables are filtered by ``mode``,
which defaults to the configured ``MODE``, so paper and live data never mix.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import Select, select

from api.deps import DbSession, Res
from api.schemas import (
    BookSnapshot,
    DailyPnl,
    DecisionOut,
    FillOut,
    MarketDetail,
    MarketOut,
    OrderOut,
    PositionOut,
    PredictionOut,
    SettlementOut,
    SignalOut,
)
from common.db.models import (
    DecisionRow,
    FillRow,
    MarketRow,
    OrderbookSnapshotRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    PredictionRow,
    RawSignalRow,
    SettlementRow,
)
from common.enums import DecisionOutcome, MarketStatus, Mode, OrderStatus
from common.money import Count

router = APIRouter(tags=["data"])

Limit = Annotated[int, Query(ge=1, le=500, description="Most rows to return.")]
Before = Annotated[
    datetime | None, Query(description="Only rows strictly older than this time (paging).")
]
ModeQuery = Annotated[Mode | None, Query(description="Trading mode; defaults to MODE.")]
Ticker = Annotated[str | None, Query(max_length=128, description="Market ticker.")]


def _mode(mode: Mode | None, resources: Res) -> Mode:
    return mode if mode is not None else resources.settings.mode


def _page(stmt: Select[Any], column: Any, before: datetime | None, limit: int) -> Select[Any]:
    if before is not None:
        stmt = stmt.where(column < before)
    return stmt.order_by(column.desc()).limit(limit)


# ===================================================================== markets


@router.get("/markets", response_model=list[MarketOut])
async def list_markets(
    db: DbSession,
    status_: Annotated[
        list[MarketStatus] | None, Query(alias="status", description="Any of these statuses.")
    ] = None,
    series: Annotated[str | None, Query(max_length=128)] = None,
    event: Annotated[str | None, Query(max_length=128)] = None,
    limit: Limit = 200,
) -> list[MarketRow]:
    """Markets in the catalog, soonest to close first."""
    stmt = select(MarketRow)
    if status_:
        stmt = stmt.where(MarketRow.status.in_(status_))
    if series:
        stmt = stmt.where(MarketRow.series_ticker == series)
    if event:
        stmt = stmt.where(MarketRow.event_ticker == event)
    stmt = stmt.order_by(MarketRow.close_time, MarketRow.ticker).limit(limit)
    return list((await db.scalars(stmt)).all())


@router.get("/markets/{ticker}", response_model=MarketDetail)
async def get_market(ticker: str, db: DbSession) -> MarketDetail:
    """One market with its rules and latest stored order book."""
    market = await db.get(MarketRow, ticker)
    if market is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown market {ticker!r}")
    book = await db.scalar(
        select(OrderbookSnapshotRow)
        .where(OrderbookSnapshotRow.market_ticker == ticker)
        .order_by(OrderbookSnapshotRow.received_ts.desc(), OrderbookSnapshotRow.seq.desc())
        .limit(1)
    )
    detail = MarketDetail.model_validate(market)
    if book is not None:
        detail = detail.model_copy(update={"book": BookSnapshot.model_validate(book)})
    return detail


# ===================================================================== signals and predictions


@router.get("/signals", response_model=list[SignalOut])
async def list_signals(
    db: DbSession,
    provider: Annotated[str | None, Query(max_length=200)] = None,
    name: Annotated[str | None, Query(max_length=200)] = None,
    subject: Annotated[str | None, Query(max_length=200, description="e.g. a station")] = None,
    before: Before = None,
    limit: Limit = 100,
) -> list[RawSignalRow]:
    """Raw signals (for example NWS forecasts and observations), newest fetch first."""
    stmt = select(RawSignalRow)
    if provider:
        stmt = stmt.where(RawSignalRow.provider == provider)
    if name:
        stmt = stmt.where(RawSignalRow.name == name)
    if subject:
        stmt = stmt.where(RawSignalRow.subject == subject)
    return list((await db.scalars(_page(stmt, RawSignalRow.fetched_at, before, limit))).all())


@router.get("/predictions", response_model=list[PredictionOut])
async def list_predictions(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    market: Ticker = None,
    before: Before = None,
    limit: Limit = 100,
) -> list[PredictionRow]:
    """Model probabilities, newest first."""
    stmt = select(PredictionRow).where(PredictionRow.mode == _mode(mode, resources))
    if market:
        stmt = stmt.where(PredictionRow.market_ticker == market)
    return list((await db.scalars(_page(stmt, PredictionRow.as_of, before, limit))).all())


# ===================================================================== trading


@router.get("/decisions", response_model=list[DecisionOut])
async def list_decisions(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    market: Ticker = None,
    outcome: DecisionOutcome | None = None,
    before: Before = None,
    limit: Limit = 100,
) -> list[DecisionRow]:
    """Strategy decisions, trades and skips alike, newest first."""
    stmt = select(DecisionRow).where(DecisionRow.mode == _mode(mode, resources))
    if market:
        stmt = stmt.where(DecisionRow.market_ticker == market)
    if outcome is not None:
        stmt = stmt.where(DecisionRow.outcome == outcome)
    return list((await db.scalars(_page(stmt, DecisionRow.decided_at, before, limit))).all())


@router.get("/orders", response_model=list[OrderOut])
async def list_orders(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    market: Ticker = None,
    status_: Annotated[list[OrderStatus] | None, Query(alias="status")] = None,
    before: Before = None,
    limit: Limit = 100,
) -> list[OrderRow]:
    """Our orders, newest first. ``status=submitted&status=resting`` gives open orders."""
    stmt = select(OrderRow).where(OrderRow.mode == _mode(mode, resources))
    if market:
        stmt = stmt.where(OrderRow.market_ticker == market)
    if status_:
        stmt = stmt.where(OrderRow.status.in_(status_))
    return list((await db.scalars(_page(stmt, OrderRow.created_at, before, limit))).all())


@router.get("/fills", response_model=list[FillOut])
async def list_fills(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    market: Ticker = None,
    before: Before = None,
    limit: Limit = 100,
) -> list[FillRow]:
    """Executed trades (simulated ones in paper mode), newest first."""
    stmt = select(FillRow).where(FillRow.mode == _mode(mode, resources))
    if market:
        stmt = stmt.where(FillRow.market_ticker == market)
    return list((await db.scalars(_page(stmt, FillRow.exchange_ts, before, limit))).all())


@router.get("/positions", response_model=list[PositionOut])
async def list_positions(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    include_flat: Annotated[bool, Query(description="Also markets now at zero.")] = False,
) -> list[PositionRow]:
    """Current holdings per market, most recently changed first."""
    stmt = select(PositionRow).where(PositionRow.mode == _mode(mode, resources))
    if not include_flat:
        stmt = stmt.where(PositionRow.position != Count.zero())
    stmt = stmt.order_by(PositionRow.as_of.desc(), PositionRow.market_ticker)
    return list((await db.scalars(stmt)).all())


@router.get("/settlements", response_model=list[SettlementOut])
async def list_settlements(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    before: Before = None,
    limit: Limit = 100,
) -> list[SettlementRow]:
    """How markets we held settled, newest first."""
    stmt = select(SettlementRow).where(SettlementRow.mode == _mode(mode, resources))
    return list((await db.scalars(_page(stmt, SettlementRow.settled_at, before, limit))).all())


@router.get("/pnl/daily", response_model=list[DailyPnl])
async def list_daily_pnl(
    db: DbSession,
    resources: Res,
    mode: ModeQuery = None,
    since: Annotated[date | None, Query(description="First day to include.")] = None,
    limit: Annotated[int, Query(ge=1, le=3660)] = 366,
) -> list[PnlDailyRow]:
    """Daily P&L and equity, oldest first (ready to draw as an equity curve)."""
    stmt = select(PnlDailyRow).where(PnlDailyRow.mode == _mode(mode, resources))
    if since is not None:
        stmt = stmt.where(PnlDailyRow.day >= since)
    rows = (await db.scalars(stmt.order_by(PnlDailyRow.day.desc()).limit(limit))).all()
    return list(reversed(rows))
