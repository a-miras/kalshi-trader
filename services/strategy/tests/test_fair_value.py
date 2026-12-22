"""The fair-value strategy on fixture books: take, make, exit and skip."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.config import RiskLimits
from common.enums import Action, DecisionOutcome, Side
from common.events import Book, Decision, Intent, Position, Prediction, PriceLevel
from common.money import Count, Money, Price, Probability
from common.protocols import Strategy
from strategy.fair_value import FairValueParams, FairValueStrategy
from strategy.fees import Fees

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
TICKER = "KXHIGHNY-26DEC22-B45.5"
FREE_MAKER = Fees()
WITH_MAKER = Fees(maker=Decimal("0.0175"))
DEFAULTS = FairValueParams.from_limits(
    RiskLimits(), take_edge=Money("0.06"), exit_edge=Money("0.03")
)
MODEL_ONLY = replace(DEFAULTS, model_weight=Decimal(1), allow_take=True, max_spread=Decimal(1))
"""Every rule on, and worth equal to the model's probability, so edges are easy to follow."""
Level = tuple[str, str]


def levels(*side: Level) -> tuple[PriceLevel, ...]:
    return tuple(PriceLevel(price=Price(p), count=Count(c)) for p, c in side)


def book(yes: Level | None, no: Level | None, at: datetime = NOW) -> Book:
    """A book from the best YES and NO bids. A NO bid of 0.55 is a YES ask of 0.45."""
    return Book(
        market_ticker=TICKER,
        seq=1,
        yes_bids=levels(yes) if yes else (),
        no_bids=levels(no) if no else (),
        received_ts=at,
    )


def predict(probability: str, as_of: datetime = NOW) -> Prediction:
    return Prediction(
        prediction_id=uuid4(),
        market_ticker=TICKER,
        model="m",
        model_version="1",
        probability=Probability(probability),
        as_of=as_of,
        expires_at=as_of + timedelta(hours=1),
    )


def holding(count: str) -> Position:
    if Count(count).is_zero():
        return Position.flat(TICKER, NOW)
    return Position(
        market_ticker=TICKER,
        position=Count(count),
        average_price=Price("0.50"),
        cost_basis=Money("5"),
        realized_pnl=Money(0),
        fees_paid=Money(0),
        as_of=NOW,
    )


def strategy(
    fees: Fees | None = FREE_MAKER, params: FairValueParams = MODEL_ONLY
) -> FairValueStrategy:
    return FairValueStrategy({TICKER: fees} if fees else {}, params)


def decide(
    probability: str,
    b: Book,
    held: str = "0",
    fees: Fees | None = FREE_MAKER,
    params: FairValueParams = MODEL_ONLY,
) -> tuple[Intent | None, Decision]:
    out = strategy(fees, params).on_prediction(predict(probability), b, holding(held))
    [decision] = [d for d in out if isinstance(d, Decision)]
    intents = [i for i in out if isinstance(i, Intent)]
    return (intents[0] if intents else None), decision


def traded(result: tuple[Intent | None, Decision]) -> Intent:
    intent, decision = result
    assert intent is not None, decision.reason
    assert decision.outcome is DecisionOutcome.TRADE
    assert decision.intent_id == intent.intent_id
    assert (decision.price, decision.edge) == (intent.limit_price, intent.expected_edge)
    return intent


def skipped(result: tuple[Intent | None, Decision]) -> str:
    intent, decision = result
    assert intent is None
    assert decision.outcome is DecisionOutcome.SKIP
    return decision.reason


# --------------------------------------------------------------------- take


def test_takes_the_ask_when_the_edge_is_large() -> None:
    i = traded(decide("0.60", book(("0.42", "10"), ("0.55", "100"))))
    assert (i.side, i.action, i.limit_price, i.post_only) == (
        Side.YES, Action.BUY, Price("0.45"), False,
    )  # fmt: skip
    # $10 buys 21: 9.45 plus a 0.37 fee. 22 would cost 9.90 + 0.39.
    assert i.count == Count(21)
    # 0.60 - 9.82 / 21, rounded down
    assert i.expected_edge == Money("0.1323")
    assert i.model_probability == Probability("0.60")


def test_takes_no_when_yes_is_overpriced() -> None:
    i = traded(decide("0.30", book(("0.45", "100"), ("0.50", "10"))))
    assert (i.side, i.limit_price, i.post_only) == (Side.NO, Price("0.55"), False)


def test_takes_only_what_is_on_offer() -> None:
    i = traded(decide("0.60", book(("0.42", "10"), ("0.55", "3.70"))))
    assert i.count == Count(3)


def test_take_needs_exactly_the_take_edge() -> None:
    # 20 at 0.45 cost 9.00 + 0.35 (0.3465 rounded up) = 0.4675 each.
    b = book(("0.44", "10"), ("0.55", "20"))
    assert not traded(decide("0.5275", b)).post_only
    assert traded(decide("0.5274", b)).post_only


# --------------------------------------------------------------------- make


def test_rests_a_bid_when_the_edge_is_too_small_to_take() -> None:
    i = traded(decide("0.50", book(("0.42", "10"), ("0.55", "100"))))
    assert (i.side, i.action, i.limit_price, i.post_only) == (
        Side.YES, Action.BUY, Price("0.43"), True,
    )  # fmt: skip
    assert i.expected_edge == Money("0.07")
    assert i.count == Count(23)


def test_joins_the_best_bid_when_the_spread_is_one_cent() -> None:
    i = traded(decide("0.49", book(("0.44", "10"), ("0.55", "100"))))
    assert (i.limit_price, i.post_only) == (Price("0.44"), True)


def test_joins_the_best_bid_when_outbidding_leaves_too_little() -> None:
    i = traded(decide("0.45", book(("0.42", "10"), ("0.55", "100"))))
    assert (i.limit_price, i.expected_edge) == (Price("0.42"), Money("0.03"))


def test_maker_fees_count_where_the_series_charges_them() -> None:
    b = book(("0.42", "10"), ("0.55", "100"))
    assert traded(decide("0.45", b)).post_only
    assert skipped(decide("0.45", b, fees=WITH_MAKER)).startswith("edge_too_small: ")


def test_cheap_contracts_need_a_larger_edge() -> None:
    b = book(("0.05", "10"), ("0.88", "100"))  # bid 5c, ask 12c
    assert traded(decide("0.12", b)).limit_price == Price("0.06")
    assert traded(decide("0.11", b)).limit_price == Price("0.05")
    assert skipped(decide("0.1099", b)).startswith("edge_too_small: ")


def test_sub_cent_books_still_get_whole_cent_bids() -> None:
    i = traded(decide("0.50", book(("0.425", "10"), ("0.545", "100"))))  # ask 0.455
    assert (i.limit_price, i.post_only) == (Price("0.43"), True)
    tight = book(("0.451", "10"), ("0.548", "100"))  # ask 0.452: no whole cent between
    assert skipped(decide("0.49", tight)).startswith("edge_too_small: ")


# --------------------------------------------------------------------- exit


def test_sells_when_the_market_pays_more_than_they_are_worth() -> None:
    i = traded(decide("0.40", book(("0.50", "100"), ("0.45", "100")), held="10"))
    assert (i.side, i.action, i.limit_price, i.count, i.post_only) == (
        Side.YES, Action.SELL, Price("0.50"), Count(10), False,
    )  # fmt: skip
    # 0.50 - 0.18 / 10 - 0.40
    assert i.expected_edge == Money("0.082")


def test_sells_no_contracts_too() -> None:
    i = traded(decide("0.60", book(("0.45", "100"), ("0.50", "6.5")), held="-10"))
    assert (i.side, i.action, i.limit_price, i.count) == (
        Side.NO, Action.SELL, Price("0.50"), Count(6),
    )  # fmt: skip


def test_exit_needs_exactly_the_exit_edge() -> None:
    b = book(("0.50", "100"), ("0.45", "100"))
    assert traded(decide("0.4520", b, held="10")).action is Action.SELL
    assert skipped(decide("0.4521", b, held="10")).startswith("edge_too_small: ")


def test_never_buys_the_side_it_does_not_hold() -> None:
    # Flat, this is a clear NO buy. Holding YES at a bid of 0.40, it can only sell.
    b = book(("0.40", "100"), ("0.50", "10"))
    assert traded(decide("0.20", b)).side is Side.NO
    i = traded(decide("0.20", b, held="5"))
    assert (i.side, i.action) == (Side.YES, Action.SELL)
    assert "NO" not in skipped(decide("0.38", b, held="5"))


def test_adds_to_the_side_it_holds() -> None:
    i = traded(decide("0.60", book(("0.42", "10"), ("0.55", "100")), held="5"))
    assert (i.side, i.action) == (Side.YES, Action.BUY)


def test_a_fraction_of_a_contract_cannot_be_sold() -> None:
    b = book(("0.90", "100"), ("0.05", "100"))
    assert skipped(decide("0.40", b, held="0.50")).startswith("edge_too_small: ")


# --------------------------------------------------------------------- the defaults


def test_by_default_the_market_price_counts_for_half() -> None:
    # Middle 0.435, model 0.60: worth 0.5175. A bid at 0.43 leaves 0.0875.
    b = book(("0.42", "10"), ("0.55", "100"))
    result = decide("0.60", b, params=DEFAULTS)
    i = traded(result)
    assert (i.limit_price, i.expected_edge) == (Price("0.43"), Money("0.0875"))
    # The risk engine checks this against the stored prediction, so it isn't blended.
    assert i.model_probability == Probability("0.60")


def test_by_default_it_never_buys_at_once() -> None:
    b = book(("0.42", "10"), ("0.55", "100"))
    assert not traded(decide("0.90", b)).post_only
    assert traded(decide("0.90", b, params=DEFAULTS)).post_only


def test_the_blend_makes_small_disagreements_a_skip() -> None:
    b = book(("0.42", "10"), ("0.55", "100"))
    assert traded(decide("0.46", b)).post_only
    assert skipped(decide("0.46", b, params=DEFAULTS)).startswith("edge_too_small: ")


def test_the_blend_applies_to_selling() -> None:
    b = book(("0.50", "100"), ("0.48", "100"))  # middle 0.51
    assert traded(decide("0.42", b, held="10")).action is Action.SELL
    # Worth (0.42 + 0.51) / 2 = 0.465; the bid pays 0.482 after fees.
    assert skipped(decide("0.42", b, held="10", params=DEFAULTS)).startswith("edge_too_small")


def test_a_wide_spread_says_nothing_about_worth() -> None:
    assert traded(decide("0.90", book(("0.40", "9"), ("0.50", "9")), params=DEFAULTS))
    reason = skipped(decide("0.90", book(("0.40", "9"), ("0.49", "9")), params=DEFAULTS))
    assert reason == "wide_spread: bid 0.40, ask 0.51"


# --------------------------------------------------------------------- skip


def test_skips_a_fair_price_and_says_why() -> None:
    result = decide("0.45", book(("0.44", "10"), ("0.54", "100")))
    assert skipped(result) == (
        "edge_too_small: bidding YES at 0.44 leaves 0.01 after fees, needs 0.03"
    )
    decision = result[1]
    assert decision.price is not None and decision.edge is not None
    assert decision.edge < Money("0.03")


@pytest.mark.parametrize(
    ("b", "fees", "code"),
    [
        (book(None, None), FREE_MAKER, "no_price"),
        (book(None, ("0.55", "10")), FREE_MAKER, "no_price"),
        (book(("0.42", "10"), ("0.55", "100")), None, "fees_unknown"),
        (
            book(("0.42", "10"), ("0.55", "100"), NOW + timedelta(hours=1)),
            FREE_MAKER,
            "prediction_expired",
        ),
    ],
)
def test_skips_when_it_cannot_judge(b: Book, fees: Fees | None, code: str) -> None:
    assert skipped(decide("0.90", b, fees=fees)).split(":")[0] == code


# --------------------------------------------------------------------- framework


def test_it_is_a_strategy_and_remembers_the_latest_prediction() -> None:
    s: Strategy = strategy()
    assert isinstance(s, Strategy)
    good, fair = book(("0.42", "10"), ("0.55", "100")), book(("0.58", "10"), ("0.40", "100"))
    flat = holding("0")
    assert s.on_book(good, flat) == []  # nothing to compare the price with
    p = predict("0.60")
    s.on_prediction(p, fair, flat)
    [intent, _] = s.on_book(good, flat)
    assert isinstance(intent, Intent) and intent.prediction_id == p.prediction_id
    # A late, older prediction changes nothing.
    assert s.on_prediction(predict("0.10", NOW - timedelta(minutes=5)), good, flat) == []
    [again, _] = s.on_book(good, flat)
    assert isinstance(again, Intent) and again.prediction_id == p.prediction_id


def test_mixed_up_markets_are_an_error() -> None:
    other = Position.flat("OTHER", NOW)
    with pytest.raises(ValueError, match="different markets"):
        strategy().on_prediction(predict("0.60"), book(None, None), other)


def test_params_must_make_sense() -> None:
    with pytest.raises(ValueError, match="take_edge"):
        FairValueParams.from_limits(RiskLimits(), take_edge=Money("0.02"), exit_edge=Money(0))
    with pytest.raises(ValueError, match="model_weight"):
        replace(DEFAULTS, model_weight=Decimal(0))
    with pytest.raises(ValueError, match="exit_edge"):
        FairValueParams.from_limits(RiskLimits(), take_edge=Money("0.06"), exit_edge=Money("-0.01"))


tick = st.integers(1, 999)
size = st.integers(1, 100_000)


@given(
    probability=st.integers(0, 10_000),
    yes=st.none() | st.tuples(tick, size),
    no=st.none() | st.tuples(tick, size),
    held=st.integers(-5000, 5000),
    fees=st.sampled_from([FREE_MAKER, WITH_MAKER]),
    params=st.sampled_from([MODEL_ONLY, DEFAULTS]),
)
def test_no_trade_ever_breaks_the_rules(
    probability: int,
    yes: tuple[int, int] | None,
    no: tuple[int, int] | None,
    held: int,
    fees: Fees,
    params: FairValueParams,
) -> None:
    def level(side: tuple[int, int] | None) -> Level | None:
        return (str(Decimal(side[0]) / 1000), str(Decimal(side[1]) / 100)) if side else None

    b = book(level(yes), level(no))
    position = str(Decimal(held) / 100)
    intent, decision = decide(str(Decimal(probability) / 10_000), b, position, fees, params)
    if intent is None:
        assert decision.outcome is DecisionOutcome.SKIP
        return
    price, count = intent.limit_price.dollars, intent.count.value
    p = Decimal(probability) / 10_000
    middle = (b.yes_bids[0].price.dollars + 1 - b.no_bids[0].price.dollars) / 2
    p = params.model_weight * p + (1 - params.model_weight) * middle
    worth = p if intent.side is Side.YES else 1 - p
    # Recompute the fee here, straight from the README's formula.
    rate = fees.maker if intent.post_only else fees.taker
    fee = rate * count * price * (1 - price)
    held_side = None if held == 0 else Side.YES if held > 0 else Side.NO
    bids = b.yes_bids if intent.side is Side.YES else b.no_bids
    asks = b.no_bids if intent.side is Side.YES else b.yes_bids
    if intent.action is Action.SELL:
        assert intent.side is held_side
        assert count <= abs(Decimal(position)) and count <= bids[0].count.value
        assert intent.limit_price == bids[0].price
        assert price - fee / count - worth >= intent.expected_edge.amount >= Decimal("0.03")
        return
    assert held_side in (None, intent.side)
    assert price * count + fee <= 10
    margin = Decimal("0.03") if intent.post_only else Decimal("0.06")
    if price < Decimal("0.10"):
        margin += Decimal("0.03")
    assert worth - price - fee / count >= intent.expected_edge.amount >= margin
    ask = 1 - asks[0].price.dollars
    assert intent.post_only or params.allow_take
    if intent.post_only:
        assert bids[0].price.dollars <= price < ask
        assert price == price.quantize(Decimal("0.01"))
    else:
        assert price == ask and count <= asks[0].count.value
