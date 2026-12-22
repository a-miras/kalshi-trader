"""Every limit with a passing and a failing case, and property tests on sizing."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from common.config import RiskLimits
from common.enums import Action, MarketStatus, Side
from common.events import Intent
from common.money import Count, Money, Price, Probability
from risk.fees import FeeRates, UnknownFeeError
from risk.rules import (
    BUY_CHECKS,
    SELL_CHECKS,
    Bankroll,
    Exposure,
    MarketInfo,
    PredictionInfo,
    RiskState,
    bankroll_problem,
    evaluate,
    kelly_count,
    loss_breach,
    max_affordable,
)

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
TICKER = "KXHIGHNY-26DEC22-B45.5"
ID = UUID(int=1)
LIMITS = RiskLimits()
NO_FEE = FeeRates(taker=Decimal(0), maker=Decimal(0))
MARKET = MarketInfo(
    ticker=TICKER,
    event_ticker="KXHIGHNY-26DEC22",
    category="Climate and Weather",
    status=MarketStatus.OPEN,
    close_time=NOW + timedelta(hours=6),
    fees=NO_FEE,
)
BANKROLL = Bankroll(
    day=date(2026, 12, 22),
    starting_equity=Money(1000),
    equity=Money(1000),
    peak_equity=Money(1000),
    updated_at=NOW,
)
STATE = RiskState(
    now=NOW,
    intent_ts=NOW,
    trading_enabled=True,
    book_received_ts=NOW - timedelta(seconds=1),
    market=MARKET,
    prediction=PredictionInfo(
        TICKER, Probability("0.70"), NOW - timedelta(minutes=5), NOW + timedelta(minutes=30)
    ),
    bankroll=BANKROLL,
    exposure=Exposure(),
    committed_count=Decimal(0),
    sellable_count=Decimal(0),
    recent_approvals=0,
)


def intent(**changes: object) -> Intent:
    """Buy 5 YES at 50c with a 70% prediction: passes everything."""
    values: dict[str, object] = {
        "intent_id": ID,
        "strategy": "fair_value",
        "market_ticker": TICKER,
        "side": Side.YES,
        "action": Action.BUY,
        "limit_price": Price("0.50"),
        "count": Count(5),
        "post_only": True,
        "prediction_id": ID,
        "model_probability": Probability("0.70"),
        "expected_edge": Money("0.20"),
        "reason": "test",
    }
    return Intent.model_validate(values | changes)


def failed(state: RiskState, i: Intent | None = None, limits: RiskLimits = LIMITS) -> set[str]:
    """Names of the checks that rejected it; empty when approved."""
    verdict = evaluate(i or intent(), state, limits)
    assert verdict.approved == (not verdict.reasons)
    return {r.split(":")[0] for r in verdict.reasons}


def count(state: RiskState = STATE, i: Intent | None = None, limits: RiskLimits = LIMITS) -> int:
    return evaluate(i or intent(), state, limits).count


def test_a_good_intent_passes_every_check() -> None:
    verdict = evaluate(intent(), STATE, LIMITS)
    assert verdict.count == 5
    assert verdict.checks == BUY_CHECKS
    assert verdict.notes == ()


# --------------------------------------------------------------------- gates


def test_trading_enabled() -> None:
    assert failed(STATE) == set()
    assert failed(replace(STATE, trading_enabled=False)) == {"trading_enabled"}
    assert failed(replace(STATE, trading_enabled=None)) == {"trading_enabled"}


def test_book_freshness() -> None:
    def at(seconds: float) -> RiskState:
        return replace(STATE, book_received_ts=NOW - timedelta(seconds=seconds))

    assert failed(at(4.999)) == set()
    assert failed(at(5)) == {"max_book_age"}
    assert failed(at(-2)) == {"max_book_age"}  # from the future: a clock is wrong
    assert failed(replace(STATE, book_received_ts=None)) == {"max_book_age"}


def test_orders_per_minute() -> None:
    assert failed(replace(STATE, recent_approvals=29)) == set()
    assert failed(replace(STATE, recent_approvals=30)) == {"max_orders_per_minute"}
    assert failed(replace(STATE, recent_approvals=None)) == {"max_orders_per_minute"}


def test_intent_age() -> None:
    assert failed(replace(STATE, intent_ts=NOW - timedelta(seconds=30))) == set()
    assert failed(replace(STATE, intent_ts=NOW - timedelta(seconds=31))) == {"max_intent_age"}


@pytest.mark.parametrize("status", [s for s in MarketStatus if s is not MarketStatus.OPEN])
def test_market_must_be_open(status: MarketStatus) -> None:
    assert failed(replace(STATE, market=replace(MARKET, status=status))) == {"market_open"}


def test_market_must_be_known_and_not_past_its_close() -> None:
    assert "market_open" in failed(replace(STATE, market=None))
    assert failed(replace(STATE, market=replace(MARKET, close_time=NOW))) == {"market_open"}


def test_prediction_freshness_and_match() -> None:
    p = STATE.prediction
    assert p is not None
    bad = [
        None,
        replace(p, expires_at=NOW),
        replace(p, as_of=NOW + timedelta(minutes=1)),
        replace(p, market_ticker="OTHER"),
        replace(p, probability=Probability("0.90")),  # not what the strategy claims
    ]
    for prediction in bad:
        assert failed(replace(STATE, prediction=prediction)) == {"prediction"}
    assert failed(STATE, intent(prediction_id=None)) == {"prediction"}
    assert failed(replace(STATE, prediction=replace(p, expires_at=NOW + timedelta(seconds=1)))) == (
        set()
    )


# --------------------------------------------------------------------- bankroll and losses


def _bankroll(**changes: object) -> RiskState:
    return replace(STATE, bankroll=replace(BANKROLL, **changes))  # type: ignore[arg-type]


def test_bankroll_must_be_known_and_current() -> None:
    assert failed(_bankroll(updated_at=NOW - timedelta(minutes=5))) == set()
    assert failed(replace(STATE, bankroll=None)) == {"bankroll"}
    assert failed(_bankroll(updated_at=NOW - timedelta(minutes=6))) == {"bankroll"}
    assert failed(_bankroll(day=date(2026, 12, 21))) == {"bankroll"}
    assert failed(_bankroll(equity=Money(0))) == {"bankroll"}
    assert failed(_bankroll(starting_equity=Money(0))) == {"bankroll"}
    assert failed(_bankroll(peak_equity=Money(0))) == {"bankroll"}


def test_daily_loss() -> None:
    assert failed(_bankroll(equity=Money("950.01"))) == set()
    assert failed(_bankroll(equity=Money("950.00"))) == {"max_daily_loss"}


def test_drawdown() -> None:
    def down_to(equity: str) -> RiskState:
        return _bankroll(starting_equity=Money(equity), equity=Money(equity))

    assert failed(down_to("800.01")) == set()
    assert failed(down_to("800.00")) == {"max_drawdown"}


def test_drawdown_is_reported_before_daily_loss() -> None:
    breach = loss_breach(replace(BANKROLL, equity=Money(700)), LIMITS)
    assert breach is not None and breach.limit == "max_drawdown"
    assert bankroll_problem(BANKROLL, NOW, timedelta(minutes=5)) is None


# --------------------------------------------------------------------- exposure caps


def test_max_order_cost() -> None:
    assert count(i=intent(count=Count(20))) == 20  # exactly $10
    verdict = evaluate(intent(count=Count(21)), STATE, LIMITS)
    assert verdict.count == 20
    assert verdict.notes == ("reduced from 21 to 20 by max_order_cost",)
    tiny = RiskLimits(max_order_cost=Money("0.49"))
    assert failed(STATE, limits=tiny) == {"max_order_cost"}


@pytest.mark.parametrize(
    ("name", "field", "cap"),
    [
        ("max_market_exposure", "market", 25),
        ("max_event_exposure", "event", 50),
        ("max_category_exposure", "category", 400),  # 40% of $1000
        ("max_total_exposure", "total", 700),  # 70% of $1000
    ],
)
def test_exposure_caps(name: str, field: str, cap: int) -> None:
    def used(amount: str) -> RiskState:
        return replace(STATE, exposure=Exposure(**{field: Decimal(amount)}))

    assert count(used(str(cap - Decimal("2.50")))) == 5  # fills the cap exactly
    assert count(used(str(cap - Decimal("2.49")))) == 4  # shrinks to fit
    assert count(used(str(cap - Decimal("0.50")))) == 1
    assert failed(used(str(cap - Decimal("0.49")))) == {name}
    assert failed(used(str(cap + 100))) == {name}


def test_caps_follow_current_equity() -> None:
    state = _bankroll(equity=Money(960))
    state = replace(state, exposure=Exposure(category=Decimal("383.50")))  # cap is now $384
    assert count(state) == 1


def test_unknown_exposure_or_category_is_rejected() -> None:
    assert failed(replace(STATE, exposure=None)) == {"exposure"}
    assert failed(replace(STATE, committed_count=None)) == {"exposure"}
    market = replace(MARKET, category=None)
    assert failed(replace(STATE, market=market)) == {"max_category_exposure"}


# --------------------------------------------------------------------- edge and Kelly


def _edge(price: str, probability: str, **changes: object) -> set[str]:
    prediction = PredictionInfo(TICKER, Probability(probability), NOW, NOW + timedelta(minutes=5))
    values: dict[str, object] = {
        "limit_price": Price(price),
        "model_probability": Probability(probability),
        "count": Count(1),
        "expected_edge": Money("0.50"),
    }
    return failed(replace(STATE, prediction=prediction), intent(**values | changes))


def test_min_edge() -> None:
    assert _edge("0.50", "0.5300") == set()
    assert _edge("0.50", "0.5299") == {"min_edge"}


def test_cheap_contracts_need_a_bigger_edge() -> None:
    assert _edge("0.10", "0.13") == set()  # at the threshold the normal margin applies
    assert _edge("0.09", "0.15") == set()
    assert _edge("0.09", "0.1499") == {"min_edge"}


def test_the_strategys_own_edge_also_counts() -> None:
    assert _edge("0.50", "0.70", expected_edge=Money("0.03")) == set()
    assert _edge("0.50", "0.70", expected_edge=Money("0.0299")) == {"min_edge"}


def test_no_side_uses_the_opposite_probability() -> None:
    assert _edge("0.50", "0.30", side=Side.NO) == set()
    assert _edge("0.50", "0.70", side=Side.NO) == {"kelly_fraction", "min_edge"}


def test_fees_reduce_the_edge() -> None:
    state = replace(STATE, market=replace(MARKET, fees=FeeRates()))
    p = PredictionInfo(TICKER, Probability("0.5480"), NOW, NOW + timedelta(minutes=5))
    state = replace(state, prediction=p)
    taker = intent(post_only=False, model_probability=p.probability, count=Count(4))
    # 4 contracts: fee 0.07 exactly, 1.75c each, so the edge is 3.05c.
    assert failed(state, taker) == set()
    # 1 contract: the fee rounds up to 2c, so the edge is only 2.8c.
    one = taker.model_copy(update={"count": Count(1)})
    assert failed(state, one) == {"min_edge"}


def test_unsupported_fees_are_rejected() -> None:
    assert failed(replace(STATE, market=replace(MARKET, fees=None))) == {"min_edge"}


def test_kelly_fraction_caps_the_position() -> None:
    # f* = (0.7 - 0.5) / 0.5 = 0.4; a quarter of that on $50 is $5, or 10 contracts.
    small = _bankroll(starting_equity=Money(50), equity=Money(50), peak_equity=Money(50))
    big = intent(count=Count(15))
    verdict = evaluate(big, small, LIMITS)
    assert verdict.count == 10
    assert verdict.notes == ("reduced from 15 to 10 by kelly_fraction",)
    assert count(replace(small, committed_count=Decimal(9)), big) == 1
    assert failed(replace(small, committed_count=Decimal(10)), big) == {"kelly_fraction"}


def test_kelly_count_matches_the_formula() -> None:
    args = (Decimal("0.6"), Decimal("0.5"), Decimal(100))
    assert kelly_count(*args, Decimal(1)) == 40  # 20% of $100 at 50c
    assert kelly_count(*args, Decimal("0.25")) == 10
    assert kelly_count(Decimal("0.5"), Decimal("0.5"), Decimal(100), Decimal(1)) == 0
    assert kelly_count(Decimal("0.6"), Decimal("0.5"), Decimal(0), Decimal(1)) == 0
    assert kelly_count(Decimal(1), Decimal(1), Decimal(100), Decimal(1)) == 0


# --------------------------------------------------------------------- sells


def test_sell_only_what_is_held() -> None:
    sell = intent(action=Action.SELL, prediction_id=None, model_probability=None)
    held = replace(STATE, sellable_count=Decimal("7.50"))
    verdict = evaluate(sell, held, LIMITS)
    assert (verdict.count, verdict.checks) == (5, SELL_CHECKS)
    assert count(replace(STATE, sellable_count=Decimal("3.50")), sell) == 3
    for nothing in (Decimal(0), Decimal("0.99"), Decimal(-2), None):
        assert failed(replace(STATE, sellable_count=nothing), sell) == {"held_position"}


def test_sell_works_without_a_bankroll_but_not_with_trading_off() -> None:
    sell = intent(action=Action.SELL)
    held = replace(STATE, sellable_count=Decimal(5), bankroll=None, exposure=None, prediction=None)
    assert failed(held, sell) == set()
    assert failed(replace(held, trading_enabled=False), sell) == {"trading_enabled"}
    assert failed(replace(held, book_received_ts=None), sell) == {"max_book_age"}
    assert failed(replace(held, recent_approvals=30), sell) == {"max_orders_per_minute"}


# --------------------------------------------------------------------- fees


def test_fee_rounding() -> None:
    fees = FeeRates()
    assert fees.total(Price("0.50"), 100, post_only=False) == Money("1.75")
    assert fees.total(Price("0.50"), 1, post_only=False) == Money("0.02")
    assert fees.total(Price("0.50"), 100, post_only=True) == Money("0.44")


def test_fee_rates_take_the_higher_reading() -> None:
    zero, one = Decimal(0), Decimal(1)
    free_maker = FeeRates.for_series(zero, {"fee_type": "quadratic", "fee_multiplier": 1})
    assert (free_maker.taker, free_maker.maker) == (Decimal("0.07"), zero)
    assert FeeRates.for_series(zero, {}).maker == Decimal("0.0175")  # unknown: charge it
    maker = FeeRates.for_series(zero, {"fee_type": "quadratic_with_maker_fees"})
    assert maker.maker == Decimal("0.0175")
    assert FeeRates.for_series(one, {"fee_type": "quadratic"}).maker == Decimal("0.0175")
    double = FeeRates.for_series(zero, {"fee_type": "quadratic", "fee_multiplier": 2.0})
    assert double.taker == Decimal("0.14")
    discount = FeeRates.for_series(zero, {"fee_type": "quadratic", "fee_multiplier": 0.5})
    assert discount.taker == Decimal("0.07")


@pytest.mark.parametrize(
    "raw",
    [
        {"fee_type": "flat"},
        {"fee_multiplier": "x"},
        {"fee_multiplier": -1},
        {"fee_multiplier": "NaN"},
    ],
)
def test_unusable_fees(raw: dict[str, object]) -> None:
    with pytest.raises(UnknownFeeError):
        FeeRates.for_series(Decimal(0), raw)


# --------------------------------------------------------------------- properties

cents = st.integers(1, 99).map(Price.from_cents)
probabilities = st.integers(0, 10_000).map(lambda n: Probability(Decimal(n) / 10_000))
edges = st.integers(-10, 40)
dollars = st.integers(0, 80_000).map(lambda n: Decimal(n) / 100)
rates = st.sampled_from([Decimal(0), Decimal("0.0175"), Decimal("0.07"), Decimal("0.14")])


@st.composite
def cases(draw: st.DrawFn) -> tuple[Intent, RiskState]:
    side, price = draw(st.sampled_from(Side)), draw(cents)
    # Mostly near the price, so that many cases have a real edge and get approved.
    near = min(max(price.dollars + Decimal(draw(edges)) / 100, Decimal(0)), Decimal(1))
    win = draw(st.one_of(st.just(Probability(near)), probabilities))
    probability = win if side is Side.YES else win.complement()
    equity = Money(draw(st.integers(1, 500_000).map(lambda n: Decimal(n) / 100)))
    rate = draw(rates)
    state = replace(
        STATE,
        market=replace(MARKET, fees=FeeRates(taker=rate, maker=rate)),
        prediction=PredictionInfo(TICKER, probability, NOW, NOW + timedelta(minutes=5)),
        bankroll=replace(BANKROLL, starting_equity=equity, equity=equity, peak_equity=equity),
        exposure=Exposure(
            market=draw(dollars) / 25,
            event=draw(dollars) / 12,
            category=draw(dollars),
            total=draw(dollars),
        ),
        committed_count=draw(st.integers(0, 5000).map(lambda n: Decimal(n) / 100)),
    )
    i = intent(
        side=side,
        limit_price=price,
        count=Count(draw(st.integers(1, 5000))),
        post_only=draw(st.booleans()),
        model_probability=probability,
        expected_edge=Money("0.99"),
    )
    return i, state


@settings(max_examples=1000)
@given(cases())
def test_an_approval_never_breaks_a_limit(case: tuple[Intent, RiskState]) -> None:
    i, state = case
    verdict = evaluate(i, state, LIMITS)
    assert 0 <= verdict.count <= i.count.floor()
    assert verdict.approved == (not verdict.reasons)
    event("approved" if verdict.approved else "rejected")
    if not verdict.approved:
        return
    market, bankroll, exposure = state.market, state.bankroll, state.exposure
    assert market and market.fees and bankroll and exposure and state.prediction
    assert state.committed_count is not None
    n, price, equity = verdict.count, i.limit_price.dollars, bankroll.equity.amount
    cost = price * n + market.fees.total(i.limit_price, n, post_only=i.post_only).amount
    assert cost <= 10
    assert exposure.market + cost <= 25
    assert exposure.event + cost <= 50
    assert exposure.category + cost <= equity * Decimal("0.40")
    assert exposure.total + cost <= equity * Decimal("0.70")
    yes = state.prediction.probability.value
    win = yes if i.side is Side.YES else 1 - yes
    assert win - cost / n >= (Decimal("0.06") if price < Decimal("0.10") else Decimal("0.03"))
    # Never more than a quarter of full Kelly, ignoring fees (fees only lower it).
    stake = (state.committed_count + n) * price
    assert stake <= Decimal("0.25") * (win - price) / (1 - price) * equity


@settings(max_examples=300)
@given(cases(), st.integers(1, 200))
def test_more_room_never_means_a_smaller_order(case: tuple[Intent, RiskState], extra: int) -> None:
    i, state = case
    assert state.exposure is not None
    fuller = replace(state.exposure, market=state.exposure.market + extra)
    assert evaluate(i, replace(state, exposure=fuller), LIMITS).count <= (
        evaluate(i, state, LIMITS).count
    )


@given(dollars, st.integers(0, 500), cents, rates)
def test_max_affordable_is_the_largest_that_fits(
    room: Decimal, upper: int, price: Price, rate: Decimal
) -> None:
    fees = FeeRates(taker=rate, maker=rate)

    def cost(n: int) -> Decimal:
        return price.dollars * n + fees.total(price, n, post_only=False).amount

    n = max_affordable(room, upper, cost)
    assert 0 <= n <= upper
    assert cost(n) <= room
    assert n == upper or cost(n + 1) > room
