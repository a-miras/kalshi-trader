"""The strategy runner on a real database: gates, one request at a time, saved rows."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from common.db.models import RiskVerdict
from common.enums import Action, DecisionOutcome, OrderStatus, Side
from common.events import Envelope, Intent
from strategy.runner import StrategyRunner
from tests.strategy.conftest import A, B, World, intents, reasons

pytestmark = pytest.mark.integration


async def ask(world: World, runner: StrategyRunner, **book: Any) -> list[Envelope[Any]]:
    """Refresh, then a new book arrives."""
    await runner.refresh()
    return await runner.on_book(world.book(**book))


async def first_trade(world: World, runner: StrategyRunner) -> Intent:
    await runner.on_prediction(world.prediction())
    [intent] = intents(await ask(world, runner))
    return intent


def test_a_trade_is_saved_then_published(world: World) -> None:
    prediction = world.prediction()

    async def body(runner: StrategyRunner) -> list[Envelope[Any]]:
        await runner.on_prediction(prediction)
        return await ask(world, runner)

    decision, intent = world.with_runner(body)
    assert (decision.type, intent.type) == ("decision", "trade.intent")
    [row] = world.decisions()
    assert row.outcome is DecisionOutcome.TRADE
    assert (row.decision_id, row.intent_id) == (
        decision.payload.decision_id,
        intent.payload.intent_id,
    )
    # The risk engine compares this with the event, field by field.
    assert row.intent is not None
    assert Intent.model_validate_json(intent.payload.model_dump_json()) == intent.payload
    assert row.intent == intent.payload.model_dump(mode="json")
    assert row.prediction_id == prediction.payload.prediction_id
    assert row.risk_verdict is None and row.risk_reasons is None
    assert row.correlation_id == intent.correlation_id == prediction.correlation_id


def test_a_skip_is_saved_once_per_prediction_and_reason(world: World) -> None:
    async def body(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction("0.44"))
        assert reasons(await ask(world, runner)) == ["edge_too_small"]
        for ask_price in ("0.46", "0.45"):
            assert await ask(world, runner, bid="0.43", ask=ask_price) == []
        await runner.on_prediction(world.prediction("0.44"))
        assert reasons(await ask(world, runner)) == ["edge_too_small"]

    world.with_runner(body)
    rows = world.decisions()
    assert [r.outcome for r in rows] == [DecisionOutcome.SKIP] * 2
    assert all(r.intent_id is None and r.price is not None for r in rows)


def test_only_live_models_and_known_markets_are_traded(world: World) -> None:
    async def body(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction(version="2"))  # shadow
        await runner.on_prediction(world.prediction(version="9"))  # not registered
        await runner.on_prediction(world.prediction(market="NOWHERE"))
        await runner.on_prediction(world.prediction(minutes=1))
        world.advance(61)
        await runner.on_prediction(world.prediction(minutes=1).model_copy())
        assert runner.waiting() == [A]

    world.with_runner(body)

    async def all_refused(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction(version="2"))
        assert runner.waiting() == []
        assert await ask(world, runner) == []

    world.with_runner(all_refused)


def test_gates_skip_with_a_reason(world: World) -> None:
    async def body(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction(minutes=10))
        await runner.refresh()
        assert reasons(await runner.consider(A)) == ["book_stale"]  # none yet

        world.set_trading(False)
        assert reasons(await ask(world, runner)) == ["trading_off"]
        world.set_trading(True)
        world.sql("UPDATE markets SET status = 'paused'")
        assert reasons(await ask(world, runner)) == ["market_closed"]
        world.sql("UPDATE markets SET status = 'open'")

        old = world.book()
        world.advance(5)
        await runner.refresh()
        assert await runner.on_book(old) == []  # stale again: already said
        world.advance(600)
        assert reasons(await ask(world, runner)) == ["prediction_expired"]
        assert await ask(world, runner) == []

    world.with_runner(body)
    assert all(r.outcome is DecisionOutcome.SKIP for r in world.decisions())


def test_nothing_is_traded_on_old_state(world: World) -> None:
    async def body(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction())
        await runner.refresh()
        world.advance(11)
        assert await runner.on_book(world.book()) == []
        assert intents(await ask(world, runner))

    world.with_runner(body)


def test_unsupported_fees_are_skipped(world: World) -> None:
    world.sql("""UPDATE series SET raw = '{"fee_type": "flat"}'""")

    async def body(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction())
        assert reasons(await ask(world, runner)) == ["fees_unknown"]

    world.with_runner(body)


def test_one_request_at_a_time_from_intent_to_position(world: World) -> None:
    async def body(runner: StrategyRunner) -> None:
        intent = await first_trade(world, runner)
        assert await ask(world, runner) == []  # waiting for the risk engine
        world.verdict(intent, RiskVerdict.APPROVED)
        world.advance(120)
        assert await ask(world, runner) == []  # waiting for the order
        order = world.order(intent, OrderStatus.RESTING)
        world.advance(1200)
        assert await ask(world, runner) == []  # the order is working
        world.fill(intent, order)
        world.sql("UPDATE orders SET status='executed', filled_count=count, remaining_count=0")
        assert await ask(world, runner) == []  # the fill isn't in the position yet
        world.position("21")
        [more] = intents(await ask(world, runner))
        assert more.side is Side.YES
        # The other market was never blocked.
        await runner.on_prediction(world.prediction(market=B))
        assert intents(await ask(world, runner, market=B))

    world.with_runner(body)


def test_an_unanswered_intent_stops_blocking_after_a_minute(world: World) -> None:
    async def body(runner: StrategyRunner) -> None:
        await first_trade(world, runner)
        world.advance(59)
        assert await ask(world, runner) == []
        world.advance(2)
        assert intents(await ask(world, runner))

    world.with_runner(body)


@pytest.mark.parametrize("refused_by", ["risk", "exchange"])
def test_a_refusal_waits_for_a_new_prediction_or_five_minutes(
    world: World, refused_by: str
) -> None:
    async def body(runner: StrategyRunner) -> None:
        intent = await first_trade(world, runner)
        if refused_by == "risk":
            world.verdict(intent, RiskVerdict.REJECTED)
        else:
            world.verdict(intent, RiskVerdict.APPROVED)
            world.order(intent, OrderStatus.REJECTED)
        world.advance(299)
        assert await ask(world, runner) == []
        world.advance(2)
        [again] = intents(await ask(world, runner))
        world.verdict(again, RiskVerdict.REJECTED)
        assert await ask(world, runner) == []
        await runner.on_prediction(world.prediction())
        assert intents(await ask(world, runner))

    world.with_runner(body)


def test_a_refused_buy_does_not_stop_a_sell(world: World) -> None:
    world.position("10")

    async def body(runner: StrategyRunner) -> None:
        intent = await first_trade(world, runner)
        world.verdict(intent, RiskVerdict.REJECTED)
        [sell] = intents(await ask(world, runner, bid="0.80", ask="0.85"))
        assert (sell.action, sell.side) == (Action.SELL, Side.YES)

    world.with_runner(body)


def test_two_services_cannot_both_ask(world: World) -> None:
    prediction = world.prediction()

    async def body(one: StrategyRunner) -> int:
        two = world.runner(one._store)
        for runner in (one, two):
            await runner.on_prediction(prediction)
            await runner.refresh()
        found = await asyncio.gather(one.on_book(world.book()), two.on_book(world.book()))
        return sum(len(intents(events)) for events in found)

    assert world.with_runner(body) == 1
    assert len(world.decisions()) == 1


def test_a_restart_remembers_predictions_and_open_requests(world: World) -> None:
    world.with_runner(lambda r: first_trade(world, r))
    world.advance(1)

    async def restarted(runner: StrategyRunner) -> None:
        await runner.load()
        assert runner.waiting() == [A]
        assert await ask(world, runner) == []  # the first request is still open
        world.advance(60)
        assert intents(await ask(world, runner))

    world.with_runner(restarted)
