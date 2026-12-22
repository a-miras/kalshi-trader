"""Paper orders from approval to the end: the database, events and cancels."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from common.db.models import ModelStatus, ModelVersionRow
from common.enums import Action, Mode, OrderStatus
from common.events import Envelope
from common.money import Count, Money, Price
from execution.manager import OrderManager
from execution.paper import PaperExchange
from tests.execution.conftest import World, types
from tests.risk.conftest import A1, A2

pytestmark = pytest.mark.integration


def test_a_resting_order_fills_from_public_trades(world: World) -> None:
    approval = world.approval()

    async def body(manager: OrderManager) -> None:
        events = await manager.approve(approval)
        assert types(events) == ["order.submitted", "order.resting"]
        assert all(e.correlation_id == approval.correlation_id for e in events)
        # 2 of 5 fill, then the rest. Seeing a trade twice changes nothing.
        first = world.trade("0.50", "2")
        reports = world.paper.on_trade(first)
        events = await manager.record(reports)
        assert types(events) == ["order.resting", "fill"]
        assert events[0].payload.filled_count == Count(2)
        assert await manager.record(reports) == []
        events = await manager.record(world.paper.on_trade(world.trade("0.48", "9", "t2")))
        assert types(events) == ["order.executed", "fill"]
        assert events[0].correlation_id == approval.correlation_id

    world.with_manager(body)
    order = world.the_order()
    assert (order.status, order.filled_count, order.remaining_count) == (
        OrderStatus.EXECUTED,
        Count(5),
        Count(0),
    )
    assert [(f.count, f.price, f.fee, f.is_taker) for f in world.fills()] == [
        (Count(2), Price("0.50"), Money(0), False),
        (Count(3), Price("0.50"), Money(0), False),
    ]
    assert world.kalshi.requests == []  # nothing is ever sent in paper mode


def test_an_order_that_takes_fills_at_once_with_fees(world: World) -> None:
    approval = world.approval(limit_price=Price("0.55"), post_only=False)
    events = world.place(approval)
    assert types(events) == ["order.submitted", "order.executed", "fill"]
    [fill] = world.fills()
    # 0.07 * 5 * 0.55 * 0.45 = 0.0867, and $2.75 + that rounds up to $2.84.
    assert (fill.price, fill.fee, fill.is_taker) == (Price("0.55"), Money("0.09"), True)


def test_a_repeated_approval_changes_nothing(world: World) -> None:
    approval = world.approval()
    world.place(approval)
    before = world.the_order()
    again = world.place(approval)
    assert types(again) == ["order.resting"]  # the news again, in case it was lost
    after = world.the_order()
    assert (after.client_order_id, after.updated_at) == (
        before.client_order_id,
        before.updated_at,
    )


# ----------------------------------------------------------------- refused before sending


def refused(world: World, approval: Envelope[Any]) -> str | None:
    assert types(world.place(approval)) == ["order.rejected"]
    order = world.orders()[-1]
    assert (order.status, order.remaining_count) == (OrderStatus.REJECTED, Count(0))
    return order.reason


def test_old_approvals_are_not_acted_on(world: World) -> None:
    approval = world.approval()
    world.advance(31)
    world.quote()
    assert refused(world, approval) == "the approval is too old"


def test_nothing_is_placed_while_trading_is_off(world: World) -> None:
    approval = world.approval()
    world.set_trading(False)
    assert refused(world, approval) == "trading is off"


def test_nothing_is_placed_in_a_closed_market(world: World) -> None:
    approval = world.approval()
    world.sql("UPDATE markets SET status = 'closed'")
    assert refused(world, approval) == "the market is not open"


def test_nothing_is_placed_on_a_replaced_forecast(world: World) -> None:
    approval = world.approval()
    world.advance(1)
    world.predict(A1)
    assert refused(world, approval) == "a newer forecast replaced it"


def test_an_approval_must_match_the_saved_decision(world: World) -> None:
    approval = world.approval()
    bigger = approval.payload.model_copy(
        update={"intent": approval.payload.intent.model_copy(update={"count": Count(9)})}
    )
    forged = approval.model_copy(update={"payload": bigger})
    assert refused(world, forged) == "the approval differs from the saved decision"


def test_an_approval_without_a_decision_is_dropped(world: World) -> None:
    approval = world.approval()
    world.sql("DELETE FROM decisions")
    assert world.place(approval) == []
    assert world.orders() == []


# ----------------------------------------------------------------- cancels


def canceled(world: World) -> str | None:
    events = world.monitor()
    assert types(events) == ["order.canceled"]
    order = world.the_order()
    assert (order.status, order.remaining_count) == (OrderStatus.CANCELED, Count(0))
    assert order.client_order_id not in world.paper
    return order.reason


def test_a_good_order_is_left_alone(world: World) -> None:
    world.place(world.approval())
    world.predict(A2)  # another market
    world.advance(3600)
    assert world.monitor() == []
    assert world.the_order().status is OrderStatus.RESTING


def test_turning_trading_off_cancels(world: World) -> None:
    world.place(world.approval())
    world.set_trading(False)
    assert canceled(world) == "trading is off"


def test_a_missing_kill_switch_row_cancels(world: World) -> None:
    world.place(world.approval())
    world.sql("DELETE FROM bot_state")
    assert canceled(world) == "trading is off"


def test_a_newer_forecast_cancels(world: World) -> None:
    world.place(world.approval())
    world.advance(1)
    world.predict(A1)
    assert canceled(world) == "a newer forecast replaced it"


def test_an_expired_forecast_cancels(world: World) -> None:
    world.place(world.approval())
    world.sql("UPDATE markets SET close_time = close_time + interval '1 year'")
    world.advance(31 * 86400)
    assert canceled(world) == "the forecast expired"


def test_a_shadow_forecast_does_not_cancel(world: World) -> None:
    world.place(world.approval())
    world.add(ModelVersionRow(model="m", version="2", status=ModelStatus.SHADOW))
    world.advance(1)
    shadow = world.predict(A1)
    world.sql(f"UPDATE predictions SET model_version = '2' WHERE prediction_id = '{shadow}'")
    assert world.monitor() == []


def test_retiring_the_model_cancels(world: World) -> None:
    world.place(world.approval())
    with Session(world.db.engine) as session:
        session.execute(update(ModelVersionRow).values(status=ModelStatus.RETIRED))
        session.commit()
    assert canceled(world) == "the forecast expired"


def test_a_closed_market_cancels(world: World) -> None:
    world.place(world.approval())
    world.advance(31 * 86400)
    assert canceled(world) == "the market closed"


def test_a_resting_sell_ignores_forecasts(world: World) -> None:
    world.position(A1, "10", "5")
    world.place(world.approval(action=Action.SELL, limit_price=Price("0.60")))
    world.advance(1)
    world.predict(A1)
    assert world.monitor() == []


def test_cancel_keeps_what_already_filled(world: World) -> None:
    approval = world.approval()

    async def body(manager: OrderManager) -> None:
        await manager.approve(approval)
        await manager.record(world.paper.on_trade(world.trade("0.50", "2")))
        await manager.cancel_all("test")

    world.with_manager(body)
    order = world.the_order()
    assert (order.status, order.filled_count) == (OrderStatus.CANCELED, Count(2))


def test_a_restart_cancels_paper_orders(world: World) -> None:
    world.place(world.approval())
    world.paper._resting.clear()  # the queue position lived in memory
    assert canceled(world) == "the paper simulator restarted"


def test_cancel_all_from_another_process_reaches_the_simulator(world: World) -> None:
    world.place(world.approval())
    simulator, world.paper = world.paper, PaperExchange(timedelta(seconds=5))
    world.with_manager(lambda m: m.cancel_all("canceled from the command line"))
    world.paper = simulator
    assert world.monitor() == []
    assert world.paper.on_trade(world.trade("0.50", "5")) == []
    assert world.the_order().reason == "canceled from the command line"


def test_other_modes_are_left_alone(world: World) -> None:
    world.place(world.approval())
    world.set_trading(False)
    world.mode = Mode.DEMO
    assert world.monitor() == []
    assert world.the_order().status is OrderStatus.RESTING


def test_a_fill_survives_a_database_outage(world: World) -> None:
    approval = world.approval()

    async def body(manager: OrderManager) -> None:
        await manager.approve(approval)
        world.sql("ALTER TABLE fills RENAME TO gone")
        with pytest.raises(Exception, match="fills"):
            await manager.record(world.paper.on_trade(world.trade("0.50", "5")))
        world.sql("ALTER TABLE gone RENAME TO fills")
        events, _ = await manager.monitor()
        assert types(events) == ["order.executed", "fill"]

    world.with_manager(body)
    assert len(world.fills()) == 1


def test_the_risk_engine_sees_the_order(world: World) -> None:
    """The market limit is $25. Reservation, order and fill each count once."""
    kwargs: dict[str, Any] = {"limit_price": Price("0.50"), "count": Count(20)}
    for _ in range(2):
        world.place(world.approval(**kwargs))
    third = world.approval(**kwargs)
    assert third.payload.approved_count == Count(10)
