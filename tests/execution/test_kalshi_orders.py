"""Orders on a fake Kalshi: lifecycle, and no duplicates whatever goes wrong."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from common.enums import Action, OrderStatus, Side
from common.events import Alert, Envelope
from common.money import Count, Money, Price
from execution.demo_check import CheckError, LossyClient, run_check
from execution.manager import OrderManager
from tests.execution.conftest import World, types
from tests.fake_kalshi.rest import DEMO, FakeKalshiRest, no_sleep
from tests.risk.conftest import A1, A2


def created(world: World) -> int:
    """How many order requests were sent."""
    return sum(
        r.method == "POST" and r.url.path.endswith("/events/orders") for r in world.kalshi.requests
    )


def body_of(world: World) -> dict[str, Any]:
    [request] = [r for r in world.kalshi.requests if r.url.path.endswith("/events/orders")]
    parsed: dict[str, Any] = json.loads(request.content)
    return parsed


# ----------------------------------------------------------------- lifecycle


@pytest.mark.integration
def test_place_partly_fill_and_cancel(demo: World) -> None:
    assert types(demo.place(demo.approval())) == ["order.submitted", "order.resting"]
    sent = body_of(demo)
    assert (sent["side"], sent["price"], sent["count"]) == ("bid", "0.5000", "5.00")
    assert (sent["post_only"], sent["time_in_force"]) == (True, "good_till_canceled")
    assert sent["order_group_id"] == "og-1"
    assert sent["client_order_id"] == str(demo.the_order().client_order_id)

    assert demo.monitor() == []
    demo.kalshi.fill("ord-1", "1.50", "0.5000")
    events = demo.monitor()
    assert types(events) == ["order.resting", "fill"]
    demo.set_trading(False)
    demo.kalshi.fill("ord-1", "1.00", "0.5000")  # just before the cancel
    demo.monitor()
    demo.monitor()
    order = demo.the_order()
    assert (order.status, order.filled_count) == (OrderStatus.CANCELED, Count("2.50"))
    assert len(demo.fills()) == 2
    assert demo.kalshi.orders["ord-1"]["status"] == "canceled"


@pytest.mark.integration
def test_an_order_that_takes_is_immediate_or_cancel(demo: World) -> None:
    demo.kalshi.offers[A1] = ("0.5500", "3.00")
    events = demo.place(demo.approval(limit_price=Price("0.55"), post_only=False))
    assert types(events) == ["order.submitted", "order.canceled", "fill"]
    assert body_of(demo)["time_in_force"] == "immediate_or_cancel"
    [fill] = demo.fills()
    assert (fill.count, fill.fee, fill.is_taker) == (Count(3), Money("0.02"), True)


@pytest.mark.integration
def test_sells_and_no_prices_are_translated(demo: World) -> None:
    demo.position(A1, "-10", "4")
    demo.kalshi.offers[A1] = ("0.4500", "5.00")
    demo.place(
        demo.approval(side=Side.NO, action=Action.SELL, limit_price=Price("0.55"), post_only=False)
    )
    sent = body_of(demo)
    assert (sent["side"], sent["price"], sent["reduce_only"]) == ("bid", "0.4500", True)
    [fill] = demo.fills()
    assert (fill.side, fill.price) == (Side.NO, Price("0.55"))


@pytest.mark.integration
def test_a_refusal_is_final(demo: World) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        error = {"code": "invalid_order", "message": "post only cross"}
        return httpx.Response(400, json={"error": error})

    demo.kalshi.overrides[("POST", "/portfolio/events/orders")] = refuse
    assert types(demo.place(demo.approval())) == ["order.submitted", "order.rejected"]
    assert demo.the_order().reason == "invalid_order: post only cross"
    assert demo.monitor() == []


@pytest.mark.integration
def test_if_kalshi_cannot_be_prepared_nothing_is_sent(demo: World) -> None:
    demo.kalshi.overrides[("GET", "/portfolio/order_groups")] = lambda _: httpx.Response(500)
    demo.place(demo.approval())
    assert created(demo) == 0
    assert demo.the_order().status is OrderStatus.REJECTED


# ----------------------------------------------------------------- no duplicates


@pytest.mark.integration
@pytest.mark.parametrize("fault", ["lost_answer", "error_after", "conflict"])
def test_an_order_whose_answer_was_lost_is_found(demo: World, fault: str) -> None:
    demo.kalshi.faults = [fault]
    approval = demo.approval()
    assert types(demo.place(approval)) == ["order.submitted"]
    demo.place(approval)  # delivered again
    demo.kalshi.orders["ord-1"]["lag"] = 1  # not visible at first
    assert demo.monitor() == []
    assert types(demo.monitor()) == ["order.resting"]
    demo.place(approval)
    assert (created(demo), len(demo.kalshi.orders)) == (1, 1)
    assert demo.the_order().exchange_order_id == "ord-1"


@pytest.mark.integration
def test_an_order_that_never_arrived_is_given_up_not_resent(demo: World) -> None:
    demo.kalshi.faults = ["lost_request"]
    approval = demo.approval()
    demo.place(approval)
    demo.advance(59)
    assert demo.monitor() == []
    demo.advance(2)
    events = demo.monitor()
    assert types(events) == ["order.rejected", "alert"]
    demo.place(approval)
    assert (created(demo), demo.kalshi.orders) == (1, {})


@pytest.mark.integration
def test_an_order_that_shows_up_late_is_canceled(demo: World) -> None:
    demo.kalshi.faults = ["lost_answer"]
    demo.place(demo.approval())
    demo.kalshi.orders["ord-1"]["lag"] = 1
    demo.advance(61)
    demo.monitor()
    assert demo.the_order().status is OrderStatus.REJECTED
    demo.kalshi.fill("ord-1", "2.00", "0.5000")
    events = demo.with_manager(lambda m: m.sweep())
    assert types(events) == ["order.canceled", "fill"]
    order = demo.the_order()
    assert (order.status, order.filled_count) == (OrderStatus.CANCELED, Count(2))
    assert demo.kalshi.orders["ord-1"]["status"] == "canceled"
    assert demo.with_manager(lambda m: m.sweep()) == []


@pytest.mark.integration
def test_a_crash_before_sending_does_not_send_later(demo: World) -> None:
    approval = demo.approval()

    async def crash(manager: OrderManager) -> None:
        await manager._store.submit(approval, demo.now, demo.config.max_approval_age)

    demo.with_manager(crash)
    demo.place(approval)
    demo.advance(61)
    demo.monitor()
    assert created(demo) == 0
    assert demo.the_order().status is OrderStatus.REJECTED


@pytest.mark.integration
def test_two_services_at_once_send_one_order(demo: World) -> None:
    approval = demo.approval()

    async def one(manager: OrderManager) -> None:
        async def other() -> list[Envelope[Any]]:
            return await asyncio.to_thread(demo.place, approval)

        await asyncio.gather(manager.approve(approval), other(), manager.approve(approval))

    demo.with_manager(one)
    assert (created(demo), len(demo.orders())) == (1, 1)


@pytest.mark.integration
def test_random_faults_never_make_a_second_order(demo: World) -> None:
    """Any mix of faults, repeats and checks: one request per approval, and no order
    left on Kalshi that we don't know about."""
    faults = st.sampled_from(["ok", "lost_answer", "lost_request", "error_after", "conflict"])
    steps = st.lists(st.sampled_from(["again", "monitor", "wait", "sweep"]), max_size=6)

    @settings(deadline=None, max_examples=60)  # each example is many database round trips
    @given(fault=faults, lag=st.integers(0, 3), steps=steps)
    def check(fault: str, lag: int, steps: list[str]) -> None:
        demo.sql("DELETE FROM fills; DELETE FROM orders; DELETE FROM decisions")
        demo.kalshi.orders.clear()
        demo.kalshi.requests.clear()
        demo.kalshi.faults, demo.kalshi.lag_reads = [fault], lag
        demo.pnl("1000")
        approval = demo.approval()

        async def run(manager: OrderManager) -> None:
            await manager.approve(approval)
            for step in steps:
                if step == "again":
                    await manager.approve(approval)
                elif step == "monitor":
                    await manager.monitor()
                elif step == "sweep":
                    await manager.sweep()
                else:
                    demo.advance(61)
            for _ in range(5):
                await manager.monitor()
                await manager.sweep()

        demo.with_manager(run)
        assert created(demo) == 1
        order = demo.the_order()
        on_kalshi = [o["status"] for o in demo.kalshi.orders.values()]
        if fault == "lost_request":
            assert on_kalshi == []
        else:
            assert on_kalshi == [order.status.value]

    check()


# ----------------------------------------------------------------- kill switch layers


@pytest.mark.integration
def test_turning_trading_off_cancels_everything_on_the_account(demo: World) -> None:
    demo.place(demo.approval())
    demo.place(demo.approval(A2))
    demo.kalshi.orders["by-hand"] = {
        "client_order_id": "", "ticker": "OTHER", "side": "bid", "price": "0.1000",
        "count": "1.00", "status": "resting", "lag": 0, "created": demo.now,
    }  # fmt: skip
    demo.set_trading(False)
    demo.monitor()
    demo.monitor()
    assert {o["status"] for o in demo.kalshi.orders.values()} == {"canceled"}
    assert {o.status for o in demo.orders()} == {OrderStatus.CANCELED}


@pytest.mark.integration
def test_one_failing_cancel_does_not_stop_the_others(demo: World) -> None:
    demo.place(demo.approval())
    demo.place(demo.approval(A2))
    demo.set_trading(False)
    path = "/portfolio/events/orders/ord-1"
    demo.kalshi.overrides[("DELETE", path)] = lambda _: httpx.Response(500)

    async def check(manager: OrderManager) -> str | None:
        return (await manager.monitor())[1]

    assert demo.with_manager(check) is not None
    assert demo.kalshi.orders["ord-2"]["status"] == "canceled"
    demo.kalshi.overrides.clear()
    demo.monitor()
    assert {o.status for o in demo.orders()} == {OrderStatus.CANCELED}


@pytest.mark.integration
def test_hitting_the_group_limit_stops_trading_until_resumed(demo: World) -> None:
    demo.place(demo.approval())
    demo.kalshi.groups["og-1"]["triggered"] = True

    async def scenario(manager: OrderManager) -> None:
        await manager.monitor()
        events = await manager.approve(second)
        assert types(events) == ["order.submitted", "order.rejected", "alert"]
        assert isinstance(events[-1].payload, Alert)
        assert not demo.bot().trading_enabled
        await manager.monitor()
        assert demo.kalshi.groups["og-1"]["triggered"] is True
        demo.set_trading(True)
        await manager.monitor()
        assert demo.kalshi.groups["og-1"]["triggered"] is False

    second = demo.approval(A2)
    demo.with_manager(scenario)
    assert demo.audit()[-1].actor == "execution"
    assert len(demo.kalshi.groups) == 1  # reused after the restart


# ----------------------------------------------------------------- demo check


def lossy(fake: FakeKalshiRest) -> LossyClient:
    return LossyClient(
        DEMO,
        fake.signer(),
        http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)),
        sleep=no_sleep,
    )


def test_the_demo_check_passes_on_a_good_exchange() -> None:
    fake = FakeKalshiRest(lag_reads=1)
    fake.offers["KXTEST-1"] = ("0.4500", "5.00")
    summary = asyncio.run(run_check(lossy(fake), sleep=no_sleep))
    assert (summary["market"], summary["copies_on_kalshi"]) == ("KXTEST-1", 1)
    assert summary["fill"]["bought"] == [{"price": "0.4500", "count": "1.00", "fee": "0.0200"}]
    assert "resting" not in {o["status"] for o in fake.orders.values()}


def test_the_demo_check_fails_if_the_order_is_refused() -> None:
    fake = FakeKalshiRest()
    refusal = httpx.Response(400, json={"error": {"code": "no", "message": "no"}})
    fake.overrides[("POST", "/portfolio/events/orders")] = lambda _: refusal
    with pytest.raises(CheckError, match="not accepted"):
        asyncio.run(run_check(lossy(fake), sleep=no_sleep))
