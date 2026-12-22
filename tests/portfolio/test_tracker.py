"""The tracker on a real database: positions, daily figures, settlements, trust."""

import asyncio
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from common.db.models import PnlDailyRow, PositionRow, SettlementRow
from common.enums import Action, KalshiEnv, Side
from common.events import Alert, Envelope, Position
from common.money import Count, Money, Price
from portfolio.store import PortfolioStore
from portfolio.tracker import StartingCashError, Tracker
from risk.store import RiskStore
from tests.portfolio.conftest import World
from tests.risk.conftest import A1, B1

pytestmark = pytest.mark.integration


def alerts(events: list[Envelope[Any]]) -> list[Alert]:
    return [e.payload for e in events if isinstance(e.payload, Alert)]


def trusted(tracker: Tracker) -> bool:
    return tracker.trusted


def close(world: World) -> None:
    """Past the close, which the fixtures set 30 days out."""
    world.advance(days=31)


# --------------------------------------------------------------------- the account value


def test_the_first_run_records_the_starting_cash(world: World) -> None:
    assert world.track() == []
    day = world.today()
    assert day.starting_equity == day.ending_equity == day.peak_equity == Money(1000)
    assert (day.trade_count, day.updated_at) == (0, world.now)
    [entry] = world.audit()
    assert (entry.action, entry.details) == ("portfolio.starting_cash", {"amount": "1000.0000"})


def test_the_starting_cash_cannot_change_later(world: World) -> None:
    world.track()
    world.config = world.config.model_copy(update={"paper_starting_cash": Money(500)})
    with pytest.raises(StartingCashError, match=r"Set it back to 1000\.0000"):
        world.track()


def test_a_trade_updates_position_and_equity(world: World) -> None:
    world.fill("0.40", "10", fee="0.17")
    events = world.track(world.quote("0.38", "0.58"))
    [event] = events
    assert isinstance(event.payload, Position)
    row = world.held()
    assert (row.position, row.cost_basis, row.average_price) == (Count(10), Money(4), Price("0.40"))
    assert (row.as_of, row.fees_paid) == (world.now, Money("0.17"))
    day = world.today()
    assert day.ending_equity == Money("999.63")  # 20c lower price, 17c fee
    assert (day.unrealized_pnl, day.fees, day.trade_count) == (Money("-0.20"), Money("0.17"), 1)
    assert day.peak_equity == Money(1000)


def test_running_again_changes_nothing(world: World) -> None:
    world.fill("0.40", "10", fee="0.17")
    world.snapshot("0.38", "0.58")
    world.track()
    before = [(r.position, r.realized_pnl, r.fees_paid) for r in world.rows(PositionRow)]
    assert world.track() == [], "no news after a restart"
    assert [(r.position, r.realized_pnl, r.fees_paid) for r in world.rows(PositionRow)] == before
    assert world.today().trade_count == 1


def test_days_add_up_across_midnight_and_time_off(world: World) -> None:
    world.fill("0.40", "10", fee="0.17")
    world.track(world.quote("0.45", "0.50"))
    first = world.today()
    assert first.ending_equity == Money("1000.33")
    world.advance(days=3)  # off for three days
    world.fill("0.50", "10", action=Action.SELL, fee="0.18")
    world.track()
    last = world.today()
    assert last.starting_equity == first.ending_equity
    assert last.ending_equity == Money("1000.65")
    assert (last.realized_pnl, last.unrealized_pnl) == (Money(1), Money("-0.50"))
    assert (last.fees, last.trade_count) == (Money("0.18"), 1)
    change = last.realized_pnl + last.unrealized_pnl - last.fees
    assert last.starting_equity + change == last.ending_equity
    assert last.peak_equity == Money("1000.65")


def test_the_peak_survives_a_fall(world: World) -> None:
    world.fill("0.40", "100")
    world.track(world.quote("0.60", "0.35"))
    world.advance(minutes=1)
    world.track(world.quote("0.30", "0.65"))
    assert world.today().ending_equity == Money(990)
    assert world.today().peak_equity == Money(1020)
    world.advance(days=1)
    world.track(world.quote("0.30", "0.65"))
    assert world.today().peak_equity == Money(1020)


def test_a_clock_that_went_back_is_refused(world: World) -> None:
    world.track()
    world.advance(days=-1)
    with pytest.raises(RuntimeError, match="clock"):
        world.track()


def test_modes_do_not_mix(world: World) -> None:
    world.fill("0.40", "10")
    world.sql("UPDATE fills SET mode = 'demo'")
    world.sql("UPDATE orders SET mode = 'demo'")
    world.track()
    assert world.rows(PositionRow) == []
    assert world.today().trade_count == 0


# --------------------------------------------------------------------- what contracts are worth


def test_prices_come_from_the_right_side_and_exchange(world: World) -> None:
    world.fill("0.30", "10", side=Side.NO)
    world.snapshot("0.60", "0.35")
    world.advance(seconds=1)
    world.snapshot("0.10", "0.85", env=KalshiEnv.PROD)  # same ticker, other exchange
    world.track()
    assert world.today().unrealized_pnl == Money("0.50")


def test_nobody_bidding_means_worth_nothing(world: World) -> None:
    world.fill("0.40", "10")
    world.track(world.quote(None, "0.98"))
    assert world.today().unrealized_pnl == Money(-4)


def test_without_any_price_it_counts_at_cost(world: World) -> None:
    async def problems(tracker: Tracker) -> dict[str, str]:
        await tracker.refresh()
        return tracker.problems

    world.fill("0.40", "10")
    world.track()
    assert world.today().ending_equity == Money(1000)
    assert world.with_tracker(problems)["prices"] == f"no price yet for {A1}"


def test_the_last_price_holds_after_the_close(world: World) -> None:
    """An emptying book must not look like a loss: it could trip the daily limit."""
    world.fill("0.40", "10")

    async def over_the_close(tracker: Tracker) -> None:
        tracker.note_book(world.quote("0.90", "0.05"))
        await tracker.refresh()
        await tracker.check()
        world.advance(minutes=1)
        tracker.note_book(world.quote(None, None))  # empty while still open
        await tracker.refresh()
        assert world.today().unrealized_pnl == Money(5)
        close(world)
        tracker.note_book(world.quote(None, "0.05"))
        await tracker.refresh()

    world.with_tracker(over_the_close)
    assert world.today().ending_equity == Money(1005)


def test_the_last_price_is_found_after_a_restart(world: World) -> None:
    world.fill("0.40", "10")
    world.snapshot("0.90", "0.05")
    close(world)
    world.snapshot(None, "0.05")
    world.track()
    assert world.today().ending_equity == Money(1005)


def test_a_market_closed_early_keeps_its_price(world: World) -> None:
    world.fill("0.40", "10")
    world.snapshot("0.90", "0.05")
    world.advance(minutes=1)
    world.sql(f"UPDATE markets SET status = 'closed' WHERE ticker = '{A1}'")
    world.track(world.quote("0.01", "0.05"))
    assert world.today().ending_equity == Money(1005)


# --------------------------------------------------------------------- settlements


def test_a_win_settles(world: World) -> None:
    world.fill("0.40", "10", fee="0.17")
    world.fill("0.20", "5", market=B1)
    world.snapshot("0.90", "0.05")
    world.track()
    close(world)
    world.finalize("yes")
    events = world.track()
    assert [e.payload.market_ticker for e in events] == [A1], "B1 has no result yet"
    row = world.settlement()
    assert (row.market_ticker, row.result, row.yes_count, row.no_count) == (
        A1, Side.YES, Count(10), Count(0),
    )  # fmt: skip
    assert (row.revenue, row.realized_pnl, row.fees) == (Money(10), Money(6), Money("0.17"))
    assert row.settled_at == world.now
    assert (world.held().position, world.held().average_price) == (Count(0), None)
    assert world.held().as_of < world.now - timedelta(days=30), "still the newest fill"
    assert world.held(B1).position == Count(5)
    assert world.today().realized_pnl == Money(6)
    assert world.today().ending_equity == Money("1005.83")


def test_a_loss_settles_even_if_no_status_ever_arrived(world: World) -> None:
    """The ingester drops an event once it closes, so our row can still say open."""
    world.fill("0.40", "10")
    close(world)
    world.finalize("no")
    world.track()
    assert (world.settlement().revenue, world.settlement().realized_pnl) == (Money(0), Money(-4))
    assert world.today().ending_equity == Money(996)


@pytest.mark.parametrize("status", ["closed", "determined", "disputed", "amended"])
def test_nothing_settles_before_it_is_final(world: World, status: str) -> None:
    world.fill("0.40", "10")
    close(world)
    world.finalize("yes")
    world.kalshi.markets[A1]["status"] = status
    world.track()
    assert world.rows(SettlementRow) == []
    assert world.held().position == Count(10)


def test_open_markets_are_not_asked_about(world: World) -> None:
    world.fill("0.40", "10")
    world.finalize("yes")
    world.track()
    assert world.kalshi.requests == []


@pytest.mark.parametrize(
    ("result", "value"), [("scalar", "0.4500"), ("", "0.4500"), ("yes", "0.5000")]
)
def test_an_unusual_settlement_waits_for_a_person(world: World, result: str, value: str) -> None:
    world.fill("0.40", "10")
    close(world)
    world.finalize(result, value=value)

    async def twice(tracker: Tracker) -> list[Alert]:
        await tracker.refresh()
        found = alerts([*await tracker.check(), *await tracker.check()])
        assert tracker.problems["unusual"] == f"settle by hand: {A1}"
        return found

    [alert] = world.with_tracker(twice)
    assert "0.45" in alert.message or "0.5" in alert.message
    assert world.held().position == Count(10)
    assert world.rows(SettlementRow) == []


def test_a_failed_lookup_is_tried_again(world: World) -> None:
    world.fill("0.40", "10")
    close(world)
    world.finalize("yes")
    world.kalshi.overrides[("GET", f"/markets/{A1}")] = lambda _: httpx.Response(500)

    async def scenario(tracker: Tracker) -> None:
        await tracker.refresh()
        await tracker.check()
        assert tracker.problems["results"] == f"no answer about {A1}"
        world.kalshi.overrides.clear()
        await tracker.check()
        assert "results" not in tracker.problems

    world.with_tracker(scenario)
    assert world.settlement().revenue == Money(10)


def test_a_fill_that_arrives_after_settlement_is_counted(world: World) -> None:
    world.fill("0.40", "10")
    close(world)
    world.finalize("yes")
    world.track()
    world.advance(days=-31)
    world.fill("0.50", "2")
    world.advance(days=31)
    world.track()
    assert (world.settlement().yes_count, world.settlement().realized_pnl) == (Count(12), Money(7))
    assert world.held().position == Count(0)


# --------------------------------------------------------------------- trust


def test_no_account_value_until_the_first_check_passes(world: World) -> None:
    async def only_refresh(tracker: Tracker) -> None:
        await tracker.refresh()

    world.fill("0.40", "10")
    world.with_tracker(only_refresh)
    assert world.held().position == Count(10), "positions are saved anyway"
    assert world.rows(PnlDailyRow) == []


def test_two_mismatches_in_a_row_freeze_the_account_value(world: World) -> None:
    world.fill("0.40", "10")

    async def scenario(tracker: Tracker) -> None:
        await tracker.refresh()
        await tracker.check()
        await tracker.refresh()
        assert trusted(tracker)
        world.sql("UPDATE orders SET filled_count = 9, status = 'canceled'")
        assert alerts(await tracker.check()) == []
        assert trusted(tracker), "once can be bad timing"
        [alert] = alerts(await tracker.check())
        assert "9.00 filled, not 10.00" in alert.message
        assert not trusted(tracker)
        frozen = world.today().updated_at
        world.advance(minutes=1)
        await tracker.refresh()
        assert world.today().updated_at == frozen
        assert alerts(await tracker.check()) == [], "one alert is enough"

        world.sql("UPDATE orders SET filled_count = 10")
        [recovered] = alerts(await tracker.check())
        assert "agree again" in recovered.title
        await tracker.refresh()
        assert world.today().updated_at == world.now

    world.with_tracker(scenario)


def test_a_mismatch_at_the_start_is_never_trusted(world: World) -> None:
    """A restart must not buy a broken account another few minutes."""
    world.fill("0.40", "10")
    world.sql("UPDATE orders SET filled_count = 9, status = 'canceled'")
    [alert] = alerts(world.track())
    assert "no longer updated" in alert.message
    assert world.rows(PnlDailyRow) == []


# --------------------------------------------------------------------- demo account


def position(count: str, fees: str) -> dict[str, Any]:
    return {
        "ticker": A1,
        "position_fp": count,
        "fees_paid_dollars": fees,
        "realized_pnl_dollars": "0.0000",
        "market_exposure_dollars": "0.0000",
    }


def test_demo_starts_from_the_kalshi_balance(demo: World) -> None:
    demo.fill("0.40", "10", fee="0.17")  # the fake balance of $100 is after this trade
    demo.kalshi.positions = [position("10.00", "0.1700")]
    demo.snapshot("0.40", "0.55")
    demo.track()
    [entry] = [a for a in demo.audit() if a.actor == "portfolio"]
    assert entry.details == {"amount": "104.1700"}
    assert demo.today().ending_equity == Money(104)  # $100 cash and $4 of contracts


def test_demo_agrees_with_kalshi_through_settlement(demo: World) -> None:
    demo.fill("0.40", "10", fee="0.17")
    demo.fill("0.55", "4", action=Action.SELL, fee="0.07")
    demo.fill("0.35", "3", side=Side.NO, fee="0.05")
    demo.kalshi.positions = [position("3.00", "0.2900")]
    assert alerts(demo.track()) == []
    assert demo.held().position == Count(3)
    close(demo)
    demo.finalize("yes")
    demo.kalshi.positions = []
    demo.kalshi.settlements = [
        {
            "ticker": A1,
            "market_result": "yes",
            "revenue": 300,
            "fee_cost": "0.2900",
            "settled_time": demo.now.isoformat(),
        }
    ]
    assert alerts(demo.track()) == []
    assert demo.settlement().revenue == Money(3)
    demo.kalshi.settlements[0]["revenue"] = 299
    [alert] = alerts(demo.track())
    assert "Kalshi paid 299 cents" in alert.message


def test_demo_notices_a_missing_fill(demo: World) -> None:
    demo.fill("0.40", "10")
    demo.kalshi.positions = [position("10.00", "0.0000")]
    demo.kalshi.fills[0]["fee_cost"] = "0.0100"
    [alert] = alerts(demo.track())
    assert "fill fill-1 differs" in alert.message


def test_kalshi_being_down_is_not_a_mismatch(demo: World) -> None:
    down = {("GET", "/portfolio/fills"): lambda _: httpx.Response(503)}

    async def scenario(tracker: Tracker) -> None:
        await tracker.refresh()
        demo.kalshi.overrides.update(down)
        assert await tracker.check() == []
        assert not trusted(tracker), "never checked"
        demo.kalshi.overrides.clear()
        await tracker.check()
        demo.kalshi.overrides.update(down)
        assert await tracker.check() == []
        assert trusted(tracker)
        assert tracker.problems["check"].startswith("records not checked")

    demo.with_tracker(scenario)


# --------------------------------------------------------------------- with the risk engine


def test_the_risk_engine_buys_only_with_the_tracker(world: World) -> None:
    [refused] = world.decide(world.intent())
    assert refused.type == "intent.rejected"
    assert any(r.startswith("bankroll") for r in refused.payload.reasons)
    world.track()
    [approved] = world.decide(world.intent())
    assert approved.type == "intent.approved"
    world.advance(minutes=6)
    [stale] = world.decide(world.intent())
    assert stale.type == "intent.rejected"


def test_a_loss_trips_the_daily_limit(world: World) -> None:
    world.track()
    world.fill("0.60", "100")
    world.track(world.quote("0.05", "0.90"))
    assert world.today().ending_equity == Money(945)
    world.check()
    assert world.bot().trading_enabled is False
    assert (world.bot().reason or "").startswith("max_daily_loss")


def test_a_position_never_hides_a_fill_from_the_risk_engine(world: World) -> None:
    """Refreshing waits for a decision in progress, and the other way round."""

    async def scenario() -> None:
        mine = PortfolioStore.from_url(world.db.async_url, world.mode, KalshiEnv.DEMO)
        risk = RiskStore.from_url(world.db.async_url)
        try:
            async with risk.begin(world.mode):
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.5), mine.begin():
                        pass
            async with asyncio.timeout(5), mine.begin():
                pass
        finally:
            await mine.aclose()
            await risk.aclose()

    asyncio.run(scenario())


def test_the_day_is_utc(world: World) -> None:
    world.now = world.now.replace(hour=23, minute=59)
    world.track()
    world.advance(minutes=2)
    world.track()
    assert [r.day for r in world.rows(PnlDailyRow)] == [date(2026, 12, 22), date(2026, 12, 23)]
