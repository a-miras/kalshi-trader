"""Headline numbers and system status for the dashboard's first page."""

from __future__ import annotations

from datetime import datetime, time
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from api.deps import DbSession, Res
from api.routes.control import bot_state
from api.schemas import DailyPnl, Overview, ServiceHeartbeat, StatusOut
from common.bus import decode_entry
from common.db.models import (
    DecisionRow,
    FillRow,
    MarketRow,
    OrderbookSnapshotRow,
    OrderRow,
    PnlDailyRow,
    PositionRow,
    PublicTradeRow,
    RawSignalRow,
)
from common.enums import DecisionOutcome, MarketStatus, Mode, OrderStatus, Stream
from common.events import Heartbeat
from common.logs import get_logger
from common.money import Count, Money

router = APIRouter(tags=["overview"])


def _money(value: object) -> Money:
    return value if isinstance(value, Money) else Money(value)  # type: ignore[arg-type]


log = get_logger(__name__)

HEARTBEAT_SCAN = 500
"""How many recent heartbeat events to look through for the latest per service."""


@router.get("/overview", response_model=Overview)
async def overview(
    db: DbSession,
    resources: Res,
    mode: Annotated[Mode | None, Query(description="Defaults to MODE.")] = None,
) -> Overview:
    """Kill switch state, latest equity and today's activity for one mode.

    "Today" is the current UTC day.
    """
    m = mode if mode is not None else resources.settings.mode
    now = resources.clock()
    day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)

    async def count(stmt: Any) -> int:
        return int(await db.scalar(stmt) or 0)

    latest = await db.scalar(
        select(PnlDailyRow).where(PnlDailyRow.mode == m).order_by(PnlDailyRow.day.desc()).limit(1)
    )
    totals = (
        await db.execute(
            select(
                func.coalesce(func.sum(PositionRow.realized_pnl), 0),
                func.coalesce(func.sum(PositionRow.fees_paid), 0),
            ).where(PositionRow.mode == m)
        )
    ).one()
    return Overview(
        mode=m,
        as_of=now,
        bot=await bot_state(db, m),
        latest_pnl=DailyPnl.model_validate(latest) if latest is not None else None,
        open_positions=await count(
            select(func.count()).where(PositionRow.mode == m, PositionRow.position != Count.zero())
        ),
        open_orders=await count(
            select(func.count()).where(
                OrderRow.mode == m,
                OrderRow.status.in_([OrderStatus.SUBMITTED, OrderStatus.RESTING]),
            )
        ),
        fills_today=await count(
            select(func.count()).where(FillRow.mode == m, FillRow.exchange_ts >= day_start)
        ),
        decisions_today=await count(
            select(func.count()).where(DecisionRow.mode == m, DecisionRow.decided_at >= day_start)
        ),
        trades_today=await count(
            select(func.count()).where(
                DecisionRow.mode == m,
                DecisionRow.decided_at >= day_start,
                DecisionRow.outcome == DecisionOutcome.TRADE,
            )
        ),
        realized_pnl_total=_money(totals[0]),
        fees_total=_money(totals[1]),
    )


@router.get("/status", response_model=StatusOut)
async def system_status(db: DbSession, resources: Res) -> StatusOut:
    """Which services are alive (latest heartbeat each) and how fresh the stored data is."""
    heartbeats: dict[tuple[str, str], ServiceHeartbeat] = {}
    try:
        entries = await resources.redis.xrevrange(Stream.SYS_HEARTBEATS.value, count=HEARTBEAT_SCAN)
    except Exception:
        log.exception("could not read heartbeats")
        entries = []
    for _, fields in entries or []:
        if fields is None:
            continue
        try:
            envelope = decode_entry(fields)
        except ValueError:
            continue
        beat = envelope.payload
        if not isinstance(beat, Heartbeat):
            continue
        key = (beat.service.value, beat.instance)
        if key not in heartbeats:  # newest first, so the first one seen is the latest
            heartbeats[key] = ServiceHeartbeat(
                service=beat.service.value,
                instance=beat.instance,
                status=beat.status,
                detail=beat.detail,
                last_seen=envelope.ts,
            )
    return StatusOut(
        as_of=resources.clock(),
        heartbeats=sorted(heartbeats.values(), key=lambda h: (h.service, h.instance)),
        last_book_snapshot=await db.scalar(select(func.max(OrderbookSnapshotRow.received_ts))),
        last_public_trade=await db.scalar(select(func.max(PublicTradeRow.exchange_ts))),
        last_signal=await db.scalar(select(func.max(RawSignalRow.fetched_at))),
        markets_open=int(
            await db.scalar(select(func.count()).where(MarketRow.status == MarketStatus.OPEN)) or 0
        ),
    )
