"""The risk engine against a real database: verdicts, exposure, kill switch, failures."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest

from common.db.models import FillRow, RiskVerdict
from common.enums import Action, AlertSeverity, Mode, OrderStatus, Side
from common.events import Alert, Envelope, Intent, IntentApproved, IntentRejected
from common.money import Count, Money, Price
from risk.service import RiskEngine
from risk.store import RiskStore
from tests.db.conftest import Database
from tests.risk.conftest import A1, A2, B1, C1, World

pytestmark = pytest.mark.integration


def approved(events: list[Envelope[Any]]) -> int:
    """The approved count; 0 if rejected."""
    payload = events[0].payload
    return payload.approved_count.floor() if isinstance(payload, IntentApproved) else 0


def reasons(events: list[Envelope[Any]]) -> set[str]:
    payload = events[0].payload
    assert isinstance(payload, IntentRejected), payload
    return {r.split(":")[0] for r in payload.reasons}


def alerts(events: list[Envelope[Any]]) -> list[Alert]:
    return [e.payload for e in events if isinstance(e.payload, Alert)]


# --------------------------------------------------------------------- verdicts


def test_an_approval_is_saved_and_carries_the_correlation_id(world: World) -> None:
    envelope = world.intent()
    [answer] = world.decide(envelope)
    assert answer.type == "intent.approved"
    assert answer.correlation_id == envelope.correlation_id
    assert answer.payload.intent == envelope.payload
    assert approved([answer]) == 5
    row = world.decision(envelope.payload)
    assert row.risk_verdict is RiskVerdict.APPROVED
    assert row.risk_approved_count == Count(5)
    assert row.risk_reasons == []
    assert row.risk_decided_at == world.now


def test_a_shrunk_approval_says_why(world: World) -> None:
    envelope = world.intent(count=Count(50))
    assert approved(world.decide(envelope)) == 20
    assert world.decision(envelope.payload).risk_reasons == [
        "reduced from 50 to 20 by max_order_cost"
    ]


def test_a_rejection_is_saved_with_every_reason(world: World) -> None:
    world.set_trading(False)
    envelope = world.intent()
    assert reasons(world.decide(envelope, books=False)) == {"trading_enabled", "max_book_age"}
    row = world.decision(envelope.payload)
    assert row.risk_verdict is RiskVerdict.REJECTED
    assert row.risk_approved_count is None
    assert row.risk_reasons is not None and len(row.risk_reasons) == 2


def test_a_repeated_intent_gets_the_same_answer(world: World) -> None:
    envelope = world.intent()
    [first] = world.decide(envelope)
    world.now += timedelta(minutes=2)
    world.set_trading(False)
    [again] = world.decide(envelope)
    assert again.payload == first.payload
    assert again.ts == first.ts  # so execution can still see how old the approval is

    rejected = world.intent()
    [first] = world.decide(rejected)
    world.set_trading(True)
    [again] = world.decide(rejected)
    assert again.payload == first.payload


def test_an_intent_must_match_its_saved_decision(world: World) -> None:
    unsaved = world.intent(saved=False)
    assert reasons(world.decide(unsaved)) == {"decision"}
    envelope = world.intent()
    changed = envelope.payload.model_copy(update={"count": Count(6)})
    forged = envelope.model_copy(update={"payload": changed})
    assert reasons(world.decide(forged)) == {"decision"}


# --------------------------------------------------------------------- exposure


def test_each_cap_counts_the_right_positions(world: World) -> None:
    world.position(A1, "-20", "10")  # NO contracts use the same room
    world.position(A2, "40", "20")
    world.position(B1, "400", "200")
    world.position(C1, "600", "300")
    envelope = world.intent()

    def room(**limits: Any) -> set[str]:
        i = world.intent()
        events = world.decide(i, **limits)
        return set() if approved(events) else reasons(events)

    # Market has $10, event $30, category $230, total $530. An order costs at least $0.50.
    assert room(max_market_exposure=Money("10.49")) == {"max_market_exposure"}
    assert room(max_event_exposure=Money("30.49")) == {"max_event_exposure"}
    assert room(max_category_exposure="0.2304") == {"max_category_exposure"}
    assert room(max_total_exposure="0.5304") == {"max_total_exposure"}
    assert (
        approved(
            world.decide(
                envelope,
                max_market_exposure=Money("10.50"),
                max_event_exposure=Money("30.50"),
                max_category_exposure="0.2305",
                max_total_exposure="0.5305",
            )
        )
        == 1
    )


def test_approvals_count_before_and_after_they_become_orders(world: World) -> None:
    first, second = world.intent(count=Count(20)), world.intent(count=Count(20))
    assert approved(world.decide(first)) == 20
    assert approved(world.decide(second)) == 20  # $20 of $25 used
    assert approved(world.decide(world.intent(count=Count(20)))) == 10
    assert reasons(world.decide(world.intent())) == {"max_market_exposure"}

    # The first becomes an order: still counted once.
    # Its fill counts until the position includes it.
    order = world.order(first.payload, count="20", filled="5")
    world.add(
        FillRow(
            fill_id="f1",
            client_order_id=order,
            exchange_order_id="x1",
            mode=world.mode,
            market_ticker=A1,
            side=Side.YES,
            action=Action.BUY,
            price=Price("0.50"),
            count=Count(5),
            fee=Money(0),
            is_taker=False,
            exchange_ts=world.now,
            correlation_id=uuid.uuid4(),
        )
    )
    assert reasons(world.decide(world.intent())) == {"max_market_exposure"}
    world.position(A1, "5", "2.50")
    assert reasons(world.decide(world.intent())) == {"max_market_exposure"}

    # The second is canceled unfilled, which frees its $10.
    world.order(second.payload, count="20", status=OrderStatus.CANCELED)
    assert approved(world.decide(world.intent(count=Count(20)))) == 20


def test_an_approval_nobody_acted_on_stops_counting(world: World) -> None:
    assert approved(world.decide(world.intent(count=Count(20)), max_market_exposure=Money(10)))
    world.now += timedelta(minutes=9)
    world.pnl("1000")
    limit = {"max_market_exposure": Money(10)}
    assert reasons(world.decide(world.intent(), **limit)) == {"max_market_exposure"}
    world.now += timedelta(minutes=1)
    assert approved(world.decide(world.intent(), **limit)) == 5


def test_other_modes_do_not_count(world: World) -> None:
    live = World(world.db, mode=Mode.LIVE)
    live.position(A1, "1000", "500")
    assert approved(world.decide(world.intent())) == 5
    world.set_trading(True)
    live.pnl("1000")
    # Paper being on says nothing about live.
    assert "trading_enabled" in reasons(live.decide(live.intent(prediction_id=live.predict(A1))))


def test_a_position_without_a_cost_is_an_error_not_free_room(world: World) -> None:
    world.position(B1, "10", "0")
    assert reasons(world.decide(world.intent())) == {"internal_error"}


def test_parallel_intents_cannot_share_the_same_room(world: World) -> None:
    envelopes = [world.intent(count=Count(20)) for _ in range(6)]

    async def together(engine: RiskEngine) -> list[int]:
        return [approved(r) for r in await asyncio.gather(*map(engine.decide, envelopes))]

    assert sorted(world.with_engine(together)) == [0, 0, 0, 10, 20, 20]


def test_orders_per_minute(world: World) -> None:
    for _ in range(2):
        assert approved(world.decide(world.intent(), max_orders_per_minute=2)) == 5
    rejected = world.decide(world.intent(), max_orders_per_minute=2)
    assert reasons(rejected) == {"max_orders_per_minute"}
    world.now += timedelta(minutes=1)
    assert approved(world.decide(world.intent(), max_orders_per_minute=2)) == 5


def test_sells_are_limited_to_what_is_held(world: World) -> None:
    def sell(count: int) -> Envelope[Intent]:
        return world.intent(action=Action.SELL, count=Count(count))

    assert reasons(world.decide(sell(5))) == {"held_position"}
    world.position(A1, "8", "4")
    assert approved(world.decide(sell(5))) == 5
    assert approved(world.decide(sell(5))) == 3  # the first sell is already using 5
    assert reasons(world.decide(sell(5))) == {"held_position"}
    no = world.intent(action=Action.SELL, side=Side.NO)
    assert reasons(world.decide(no)) == {"held_position"}


# --------------------------------------------------------------------- kill switch


def test_daily_loss_stops_trading_until_the_next_day(world: World) -> None:
    world.pnl("950.01")
    assert world.check() == []
    world.pnl("950")
    [alert] = alerts(world.check())
    assert alert.severity is AlertSeverity.CRITICAL
    bot = world.bot()
    assert (bot.trading_enabled, bot.updated_by) == (False, "risk")
    assert bot.reason is not None and bot.reason.startswith("max_daily_loss")
    assert world.audit()[-1].action == "kill_switch.trip"
    assert world.check() == []  # one alert, not one per check

    # Recovering the same day does not turn it back on.
    world.pnl("990")
    assert world.check() == []
    assert not world.bot().trading_enabled

    # The next day needs fresh figures first.
    world.now += timedelta(hours=9)
    assert world.check() == []
    world.pnl("950", start="950")
    [alert] = alerts(world.check())
    assert alert.severity is AlertSeverity.WARNING
    assert world.bot().trading_enabled
    assert approved(world.decide(world.intent())) == 5


def test_resuming_by_hand_the_same_day_trips_again(world: World) -> None:
    world.pnl("940")
    world.check()
    world.set_trading(True)
    assert len(alerts(world.check())) == 1
    assert not world.bot().trading_enabled


def test_a_manual_stop_is_never_undone(world: World) -> None:
    world.pnl("940")
    world.check()
    world.set_trading(False)  # someone also pressed the button
    world.now += timedelta(days=1)
    world.pnl("940", start="940")
    assert world.check() == []
    assert not world.bot().trading_enabled


def test_an_intent_trips_the_switch_without_waiting_for_the_monitor(world: World) -> None:
    world.pnl("940")
    events = world.decide(world.intent())
    assert reasons(events) == {"trading_enabled", "max_daily_loss"}
    assert len(alerts(events)) == 1
    assert not world.bot().trading_enabled


def test_drawdown_stays_off_until_a_manual_resume(world: World) -> None:
    world.pnl("800", start="810")
    assert len(alerts(world.check())) == 1
    reason = world.bot().reason
    assert reason is not None and reason.startswith("max_drawdown")
    world.now += timedelta(days=3)
    world.pnl("800", start="800")
    assert world.check() == []
    assert not world.bot().trading_enabled

    # After a review, drawdown is measured from the equity at the restart.
    world.set_trading(True)
    assert world.check() == []
    assert approved(world.decide(world.intent())) == 5
    world.now += timedelta(days=1)
    world.pnl("645", start="645")
    assert world.check() == []
    world.pnl("640", start="645")  # 20% below $800
    assert len(alerts(world.check())) == 1


def test_an_intent_right_after_a_manual_resume_is_judged_normally(world: World) -> None:
    world.pnl("790", start="790")
    world.check()
    world.set_trading(True)
    assert approved(world.decide(world.intent())) == 5  # before any monitor check
    assert world.bot().trading_enabled


def test_a_new_high_after_a_resume_raises_the_drawdown_peak(world: World) -> None:
    world.pnl("800", start="800")
    world.check()
    world.set_trading(True)
    world.check()
    world.pnl("900", start="900")
    world.check()
    world.pnl("721", start="721")
    assert world.check() == []
    world.pnl("720", start="720")  # 20% below $900, not $800
    assert len(alerts(world.check())) == 1

    # Once the all-time peak is beaten, it is used again.
    world.set_trading(True)
    world.check()
    world.pnl("961", start="961", peak="1200")
    assert world.check() == []
    world.pnl("960", start="960", peak="1200")
    assert len(alerts(world.check())) == 1


def test_a_drawdown_during_a_daily_loss_stop_blocks_the_restart(world: World) -> None:
    world.pnl("940")
    world.check()
    world.pnl("790")
    assert len(alerts(world.check())) == 1
    world.now += timedelta(days=1)
    world.pnl("850", start="790")
    assert world.check() == []
    assert not world.bot().trading_enabled


def test_kill_by_hand(world: World) -> None:
    [alert] = alerts(world.with_engine(lambda e: e.kill("testing")))
    assert alert.message == "testing"
    assert (world.bot().trading_enabled, world.bot().updated_by) == (False, "cli")
    assert world.audit()[-1].actor == "cli"
    assert reasons(world.decide(world.intent())) == {"trading_enabled"}


# --------------------------------------------------------------------- failing closed


def test_a_new_database_approves_nothing(migrated_db: Database) -> None:
    empty = World(migrated_db)
    envelope = empty.intent(saved=False, prediction_id=uuid.uuid4())
    assert reasons(empty.decide(envelope)) == {"decision"}


def test_no_bankroll_means_no(world: World) -> None:
    world.sql("DELETE FROM pnl_daily")
    assert reasons(world.decide(world.intent())) == {"bankroll"}
    world.pnl("1000")
    world.now += timedelta(minutes=6)
    assert reasons(world.decide(world.intent())) == {"bankroll"}
    _, problem = world.with_engine(lambda e: e.check_limits())
    assert problem is not None and problem.startswith("bankroll")


def test_a_missing_kill_switch_row_means_off(world: World) -> None:
    world.sql("DELETE FROM bot_state")
    assert reasons(world.decide(world.intent())) == {"trading_enabled"}


def test_an_unreachable_database_rejects(world: World) -> None:
    envelope = world.intent()

    async def unreachable(engine: RiskEngine) -> list[Envelope[Any]]:
        engine._store = RiskStore.from_url("postgresql+asyncpg://nobody:x@127.0.0.1:1/none")
        return await engine.decide(envelope)

    assert reasons(world.with_engine(unreachable)) == {"internal_error"}
    assert world.decision(envelope.payload).risk_verdict is None


def test_a_broken_table_or_a_timeout_rejects(world: World) -> None:
    slow = world.intent()

    async def locked(engine: RiskEngine) -> list[Envelope[Any]]:
        engine._config = engine._config.model_copy(update={"decision_timeout": 0.2})
        async with engine._store.begin(world.mode):  # someone holds the lock
            return await engine.decide(slow)

    assert reasons(world.with_engine(locked)) == {"internal_error"}
    assert world.decision(slow.payload).risk_verdict is None

    world.sql("ALTER TABLE positions RENAME TO positions_gone")
    broken = world.intent()
    assert reasons(world.decide(broken)) == {"internal_error"}
    assert world.decision(broken.payload).risk_verdict is None
