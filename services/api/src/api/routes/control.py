"""Kill switch, effective settings and the audit log.

The kill switch is layer 1 of three (README, "Risk"): it sets
``bot_state.trading_enabled`` for one mode. Every trading service checks that
flag, and the execution service cancels resting orders when it goes off. Each
change is written to ``audit_log`` in the same transaction and announced with an
``alert`` event on the bus.

Settings are read only for now: risk limits come from ``RISK_*`` variables and
a change needs a restart (see the API runbook).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import DbSession, Res, Resources
from api.schemas import (
    AuditEntry,
    BotState,
    KillSwitchRequest,
    ResumeRequest,
    RiskLimitsOut,
    SettingsOut,
)
from common.db.models import AuditLogRow, BotStateRow
from common.enums import AlertSeverity, Mode, Source
from common.events import Alert, new_envelope
from common.logs import correlation_context, get_logger

router = APIRouter(tags=["control"])
log = get_logger(__name__)

ACTOR = "dashboard"
TRADING_MODES = (Mode.PAPER, Mode.DEMO, Mode.LIVE)


def _state(mode: Mode, row: BotStateRow | None) -> BotState:
    if row is None:
        # No row yet: trading has never been switched on (fails closed).
        return BotState(
            mode=mode,
            trading_enabled=False,
            reason=None,
            tripped_at=None,
            updated_by=None,
            updated_at=None,
        )
    return BotState(
        mode=row.mode,
        trading_enabled=row.trading_enabled,
        reason=row.reason,
        tripped_at=row.tripped_at,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


async def bot_state(db: AsyncSession, mode: Mode) -> BotState:
    """The kill switch state for one mode."""
    return _state(mode, await db.get(BotStateRow, mode))


@router.get("/bot-state", response_model=list[BotState])
async def list_bot_state(db: DbSession) -> list[BotState]:
    """Kill switch state for paper, demo and live."""
    rows = {row.mode: row for row in (await db.scalars(select(BotStateRow))).all()}
    return [_state(mode, rows.get(mode)) for mode in TRADING_MODES]


async def _set_trading(
    resources: Resources,
    db: AsyncSession,
    *,
    mode: Mode,
    enabled: bool,
    reason: str,
) -> BotState:
    if resources.settings.dashboard_public_demo:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "read-only public demo")
    now: datetime = resources.clock()
    correlation_id = uuid.uuid4()
    action = "kill_switch.resume" if enabled else "kill_switch.trip"
    values = {
        "mode": mode,
        "trading_enabled": enabled,
        "updated_by": ACTOR,
        "updated_at": now,
    }
    if not enabled:
        values |= {"reason": reason, "tripped_at": now}
    upsert = insert(BotStateRow).values(values)
    upsert = upsert.on_conflict_do_update(
        index_elements=[BotStateRow.mode],
        set_={k: upsert.excluded[k] for k in values if k != "mode"},
    )
    with correlation_context(correlation_id):
        await db.execute(upsert)
        db.add(
            AuditLogRow(
                ts=now,
                actor=ACTOR,
                action=action,
                target="bot_state",
                mode=mode,
                details={"trading_enabled": enabled, "reason": reason},
                correlation_id=correlation_id,
            )
        )
        await db.commit()
        resources.metrics.kill_switch.labels("resume" if enabled else "trip").inc()
        log.warning(action, mode=mode.value, reason=reason)
        alert = Alert(
            severity=AlertSeverity.WARNING if enabled else AlertSeverity.CRITICAL,
            title=f"Trading {'resumed' if enabled else 'stopped'} ({mode.value})",
            message=reason,
            dedupe_key=f"kill_switch.{mode.value}",
        )
        try:
            await resources.publisher.publish(
                new_envelope(
                    alert, source=Source.API, mode=mode, correlation_id=correlation_id, ts=now
                )
            )
        except Exception:  # the database is the record; the alert is best effort
            log.exception("kill switch alert not published")
    return await bot_state(db, mode)


@router.post("/kill-switch", response_model=BotState)
async def trip_kill_switch(body: KillSwitchRequest, db: DbSession, resources: Res) -> BotState:
    """Stop trading in one mode now. Always allowed, even if trading is already off."""
    return await _set_trading(
        resources, db, mode=Mode(body.mode), enabled=False, reason=body.reason
    )


@router.post("/kill-switch/resume", response_model=BotState)
async def resume_trading(body: ResumeRequest, db: DbSession, resources: Res) -> BotState:
    """Turn trading back on in one mode. Needs a reason and ``confirm: true``."""
    return await _set_trading(resources, db, mode=Mode(body.mode), enabled=True, reason=body.reason)


@router.get("/settings", response_model=SettingsOut)
async def get_settings(resources: Res) -> SettingsOut:
    """The configuration services are running with. No secrets."""
    s = resources.settings
    r = s.risk
    return SettingsOut(
        mode=s.mode,
        kalshi_env=s.kalshi_env.value,
        dashboard_public_demo=s.dashboard_public_demo,
        llm_daily_budget_usd=s.llm_daily_budget_usd,
        risk=RiskLimitsOut(
            max_order_cost=r.max_order_cost,
            max_market_exposure=r.max_market_exposure,
            max_event_exposure=r.max_event_exposure,
            max_category_exposure=str(r.max_category_exposure),
            max_total_exposure=str(r.max_total_exposure),
            max_daily_loss=str(r.max_daily_loss),
            max_drawdown=str(r.max_drawdown),
            max_orders_per_minute=r.max_orders_per_minute,
            min_edge=r.min_edge,
            low_price_threshold=r.low_price_threshold,
            low_price_extra_margin=r.low_price_extra_margin,
            max_book_age_seconds=str(r.max_book_age.total_seconds()),
            kelly_fraction=str(r.kelly_fraction),
        ),
    )


@router.get("/audit-log", response_model=list[AuditEntry])
async def list_audit_log(
    db: DbSession,
    before: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AuditLogRow]:
    """Control actions (kill switch and so on), newest first."""
    stmt = select(AuditLogRow)
    if before is not None:
        stmt = stmt.where(AuditLogRow.ts < before)
    stmt = stmt.order_by(AuditLogRow.ts.desc(), AuditLogRow.id.desc()).limit(limit)
    return list((await db.scalars(stmt)).all())
