"""The strategy and the risk engine together, on one database."""

from __future__ import annotations

from decimal import Decimal

import pytest

from common.config import RiskLimits
from common.db.models import PnlDailyRow
from common.enums import Action
from common.events import IntentApproved
from common.money import Money, Price
from risk.config import load_risk_settings
from risk.fees import FeeRates
from risk.service import RiskEngine
from risk.store import RiskStore
from strategy.fees import Fees
from strategy.runner import StrategyRunner
from tests.strategy.conftest import World


@pytest.mark.integration
def test_the_risk_engine_accepts_an_intent_as_saved(world: World) -> None:
    world.sql("UPDATE series SET category = 'Weather'")
    world.add(
        PnlDailyRow(
            mode=world.mode,
            day=world.now.date(),
            starting_equity=Money(1000),
            ending_equity=Money(1000),
            peak_equity=Money(1000),
            realized_pnl=Money(0),
            unrealized_pnl=Money(0),
            fees=Money(0),
            trade_count=0,
            updated_at=world.now,
        )
    )

    async def body(runner: StrategyRunner) -> None:
        await runner.on_prediction(world.prediction())
        await runner.refresh()
        _, intent = await runner.on_book(world.book())
        store = RiskStore.from_url(world.db.async_url)
        try:
            engine = RiskEngine(
                store=store,
                limits=RiskLimits(),
                config=load_risk_settings(env_file=None),
                mode=world.mode,
                clock=world.clock,
            )
            engine.note_book(world.book())
            [answer] = await engine.decide(intent)
        finally:
            await store.aclose()
        assert isinstance(answer.payload, IntentApproved)
        assert answer.payload.approved_count == intent.payload.count
        # Approved but not ordered yet: the strategy waits.
        await runner.refresh()
        assert await runner.on_book(world.book()) == []

    world.with_runner(body)


@pytest.mark.parametrize("fee_type", ["quadratic", "quadratic_with_maker_fees"])
def test_both_fee_models_agree_on_whole_cent_prices(fee_type: str) -> None:
    raw = {"fee_type": fee_type, "fee_multiplier": 1}
    ours, theirs = Fees.from_kalshi(raw), FeeRates.for_series(Decimal(0), raw)
    for cents in range(1, 100):
        price = Price.from_cents(cents)
        for count in (1, 3, 22, 100):
            for maker in (True, False):
                assert ours.order_fee(price, count, Action.BUY, maker=maker) == theirs.total(
                    price, count, post_only=maker
                )
