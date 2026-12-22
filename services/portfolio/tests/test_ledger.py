"""The money math: worked examples, and rules that must hold for any trades."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import given
from hypothesis import strategies as st

from common.enums import Action, Side
from common.money import Count, Money, Price
from portfolio.checks import check_totals
from portfolio.ledger import MarketLedger, Result, Trade, build, totals

T0 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
M = "HIGHNY-A-1"


def fill(
    n: int, side: Side, action: Action, price: str, count: str, fee: str = "0", market: str = M
) -> Trade:
    ts = T0 + timedelta(seconds=n)
    return Trade.of(f"f{n}", market, side, action, Price(price), Count(count), Money(fee), ts)


def ledger(*trades: Trade, result: Side | None = None) -> MarketLedger:
    results = {} if result is None else {M: Result(result, T0 + timedelta(days=1))}
    return build(trades, results)[M]


def test_buying_adds_up_at_average_cost() -> None:
    x = ledger(
        fill(1, Side.YES, Action.BUY, "0.40", "10", "0.17"),
        fill(2, Side.YES, Action.BUY, "0.50", "10", "0.18"),
    )
    assert (x.position, x.cost_basis, x.average_price) == (Count(20), Money(9), Price("0.45"))
    assert (x.realized, x.fees, x.trades) == (Decimal(0), Decimal("0.35"), 2)
    assert x.last_trade == T0 + timedelta(seconds=2)


def test_a_partial_sell_takes_out_its_share_of_the_cost() -> None:
    x = ledger(
        fill(1, Side.YES, Action.BUY, "0.40", "10"),
        fill(2, Side.YES, Action.SELL, "0.55", "4"),
    )
    assert (x.position, x.cost_basis) == (Count(6), Money("2.40"))
    assert x.realized == Decimal("0.60")


def test_no_contracts_count_down() -> None:
    bought = fill(1, Side.NO, Action.BUY, "0.30", "5")
    x = ledger(bought)
    assert (x.position, x.average_price, x.cost_basis) == (Count(-5), Price("0.30"), Money("1.50"))
    sold = ledger(bought, fill(2, Side.NO, Action.SELL, "0.45", "5"))
    assert (sold.position, sold.average_price, sold.cost_basis) == (Count(0), None, Money(0))
    assert sold.realized == Decimal("0.75")


def test_buying_the_other_side_closes_first() -> None:
    """A YES and a NO contract together always pay $1, so Kalshi pays that at once."""
    x = ledger(
        fill(1, Side.YES, Action.BUY, "0.40", "10"),
        fill(2, Side.NO, Action.BUY, "0.50", "15"),
    )
    assert x.realized == Decimal("1.00")  # 10 pairs that cost 90 cents each
    assert (x.position, x.cost_basis) == (Count(-5), Money("2.50"))


def test_a_win_pays_a_dollar_and_a_loss_nothing() -> None:
    buy = fill(1, Side.YES, Action.BUY, "0.40", "10", "0.17")
    won, lost = ledger(buy, result=Side.YES), ledger(buy, result=Side.NO)
    assert won.settled is not None and lost.settled is not None
    assert (won.settled.payout, won.realized) == (Money(10), Decimal(6))
    assert (lost.settled.payout, lost.realized) == (Money(0), Decimal(-4))
    for x in (won, lost):
        assert (x.position, x.cost_basis, x.settled) == (Count(0), Money(0), x.settled)
        assert (x.settled and x.settled.yes, x.fees) == (Count(10), Decimal("0.17"))
    no = ledger(fill(1, Side.NO, Action.BUY, "0.30", "3"), result=Side.NO)
    assert no.settled is not None
    assert (no.settled.no, no.settled.payout, no.realized) == (Count(3), Money(3), Decimal("2.10"))


def test_order_of_arrival_does_not_matter() -> None:
    a = fill(1, Side.YES, Action.BUY, "0.40", "10")
    b = fill(2, Side.YES, Action.SELL, "0.55", "4")
    assert ledger(b, a) == ledger(a, b)


def test_totals_value_open_contracts_at_the_mark() -> None:
    ledgers = build([fill(1, Side.YES, Action.BUY, "0.40", "10", "0.17")], {})
    t = totals(ledgers, {M: Decimal("0.38")})
    assert (t.realized, t.unrealized, t.fees) == (Money(0), Money("-0.20"), Money("0.17"))
    assert (t.change, t.trades) == (Money("-0.37"), 1)
    assert totals(ledgers, {}).unrealized == Money(0), "no price yet: counted at cost"


def test_an_open_position_never_seems_free() -> None:
    x = ledger(fill(1, Side.YES, Action.BUY, "0.0010", "0.01"))
    assert x.cost_basis == Money("0.0001")


trades = st.lists(
    st.tuples(
        st.sampled_from(["A", "B"]),
        st.sampled_from(Side),
        st.sampled_from(Action),
        st.integers(1, 9999).map(lambda n: Decimal(n).scaleb(-4)),
        st.integers(1, 100_000).map(lambda n: Decimal(n).scaleb(-2)),
        st.integers(0, 500).map(lambda n: Decimal(n).scaleb(-4)),
    ),
    max_size=25,
).map(
    lambda rows: [
        fill(n, side, action, str(price), str(count), str(fee), market)
        for n, (market, side, action, price, count, fee) in enumerate(rows)
    ]
)
prices = st.integers(0, 10_000).map(lambda n: Decimal(n).scaleb(-4))


@given(trades, prices, prices, st.sampled_from([None, *Side]))
def test_profit_equals_money_in_and_out(
    made: list[Trade], a: Decimal, b: Decimal, result: Side | None
) -> None:
    """Exactly, for any trades: the second way of working it out finds no difference."""
    results = {} if result is None else {"A": Result(result, T0 + timedelta(days=1))}
    ledgers = build(made, results)
    assert check_totals(made, results, ledgers, {"A": a, "B": b}) == []
    for x in ledgers.values():
        assert (x.net == 0) == (x.position == Count(0))
        assert x.cost >= 0
        assert (x.cost_basis > Money(0)) == (x.net != 0)
        assert x.average_price is None or Price(0) <= x.average_price <= Price(1)


@given(trades)
def test_a_wrong_ledger_is_found(made: list[Trade]) -> None:
    ledgers = build(made, {})
    for x in ledgers.values():
        x.realized += Decimal("0.01")
    assert len(check_totals(made, {}, ledgers, {})) == len(ledgers)
    assert len(check_totals(made, {}, {}, {})) >= sum(x.net != 0 for x in ledgers.values())
