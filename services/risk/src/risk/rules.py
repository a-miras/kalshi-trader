"""The risk rules: pure functions from (intent, state, limits) to a verdict.

No I/O and no clock reads, so the same rules run live and in backtests. Missing
state is ``None`` and always fails the check that needs it.

A buy goes through three steps:

1. **Gates** that need no size: kill switch, loss limits, freshness, order rate.
2. **Sizing**: the smallest of the strategy's count, fractional Kelly and the
   room left under each exposure cap. Costs include the estimated fee.
3. **Edge**, recomputed at the final size, because fees round up per order.

A sell only reduces risk, so it skips the bankroll, Kelly, exposure and edge
checks, but it can never sell more than is held.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from common.config import RiskLimits
from common.enums import Action, MarketStatus, Side
from common.events import Intent
from common.money import Count, Money, Price, Probability
from risk.fees import FeeRates

__all__ = [
    "BUY_CHECKS",
    "SELL_CHECKS",
    "Bankroll",
    "Breach",
    "Exposure",
    "MarketInfo",
    "PredictionInfo",
    "RiskState",
    "Verdict",
    "bankroll_problem",
    "evaluate",
    "kelly_count",
    "loss_breach",
    "max_affordable",
]

_ONE = Decimal(1)
_ZERO = Decimal(0)
CLOCK_TOLERANCE = timedelta(seconds=1)
"""How far in the future a timestamp may be before it counts as wrong."""

SELL_CHECKS = (
    "trading_enabled",
    "max_intent_age",
    "market_open",
    "max_book_age",
    "max_orders_per_minute",
    "held_position",
)
"""Checks an approved sell has passed."""

BUY_CHECKS = (
    "trading_enabled",
    "max_intent_age",
    "market_open",
    "max_book_age",
    "max_orders_per_minute",
    "prediction",
    "bankroll",
    "max_drawdown",
    "max_daily_loss",
    "kelly_fraction",
    "max_order_cost",
    "max_market_exposure",
    "max_event_exposure",
    "max_category_exposure",
    "max_total_exposure",
    "min_edge",
)
"""Checks an approved buy has passed."""


@dataclass(frozen=True, slots=True)
class MarketInfo:
    ticker: str
    event_ticker: str
    category: str | None
    status: MarketStatus
    close_time: datetime
    fees: FeeRates | None
    """None when the series' fee structure isn't supported."""


@dataclass(frozen=True, slots=True)
class PredictionInfo:
    """The stored prediction an intent refers to."""

    market_ticker: str
    probability: Probability
    as_of: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Bankroll:
    """Account value, from the portfolio service's ``pnl_daily`` row."""

    day: date
    starting_equity: Money
    equity: Money
    peak_equity: Money
    """The peak that drawdown is measured from."""
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class Exposure:
    """Money at risk: positions, open buy orders and approvals not yet ordered."""

    market: Decimal = _ZERO
    event: Decimal = _ZERO
    category: Decimal = _ZERO
    total: Decimal = _ZERO


@dataclass(frozen=True, slots=True)
class RiskState:
    """Everything known when an intent is judged. ``None`` means unknown."""

    now: datetime
    intent_ts: datetime
    trading_enabled: bool | None
    book_received_ts: datetime | None
    market: MarketInfo | None
    prediction: PredictionInfo | None
    bankroll: Bankroll | None
    exposure: Exposure | None
    committed_count: Decimal | None
    """Contracts of the intent's side held or being bought (Kelly target used up)."""
    sellable_count: Decimal | None
    """Contracts of the intent's side held and not already being sold."""
    recent_approvals: int | None
    """Intents approved in the last minute."""
    max_intent_age: timedelta = timedelta(seconds=30)
    max_bankroll_age: timedelta = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class Breach:
    """A loss limit that must trip the kill switch."""

    limit: str
    """``max_daily_loss`` or ``max_drawdown``."""
    reason: str


@dataclass(frozen=True, slots=True)
class Verdict:
    """The answer to one intent. ``count`` is 0 when rejected."""

    count: int
    checks: tuple[str, ...] = ()
    """Checks passed (approvals only)."""
    reasons: tuple[str, ...] = ()
    """One entry per failed check (rejections only)."""
    notes: tuple[str, ...] = ()
    """What shrank an approved order, if anything did."""

    @property
    def approved(self) -> bool:
        return self.count > 0


# --------------------------------------------------------------------- loss limits


def bankroll_problem(bankroll: Bankroll | None, now: datetime, max_age: timedelta) -> str | None:
    """Why the bankroll can't be used, or None if it can."""
    if bankroll is None:
        return "bankroll: unknown"
    if bankroll.day != now.astimezone(UTC).date():
        return f"bankroll: no figures for today yet, latest is {bankroll.day}"
    age = _age(bankroll.updated_at, now)
    if age is None or age > max_age:
        return f"bankroll: last updated {bankroll.updated_at.isoformat(timespec='seconds')}"
    if bankroll.equity.amount <= 0 or bankroll.starting_equity.amount <= 0:
        return "bankroll: equity is not above zero"
    if bankroll.peak_equity.amount <= 0:
        return "bankroll: peak equity is not above zero"
    return None


def loss_breach(bankroll: Bankroll, limits: RiskLimits) -> Breach | None:
    """The loss limit reached, if any. Drawdown first: it needs a manual restart."""
    peak, equity = bankroll.peak_equity.amount, bankroll.equity.amount
    allowed = peak * limits.max_drawdown
    if peak - equity >= allowed:
        return Breach(
            "max_drawdown",
            f"max_drawdown: down {_usd(peak - equity)} from peak {_usd(peak)},"
            f" limit {_usd(allowed)}",
        )
    start = bankroll.starting_equity.amount
    allowed = start * limits.max_daily_loss
    if start - equity >= allowed:
        return Breach(
            "max_daily_loss",
            f"max_daily_loss: lost {_usd(start - equity)} today, limit {_usd(allowed)}",
        )
    return None


# --------------------------------------------------------------------- sizing


def kelly_count(
    probability: Decimal, cost: Decimal, bankroll: Decimal, fraction: Decimal
) -> Decimal:
    """Contracts to hold in total under fractional Kelly.

    ``probability`` is the chance this side wins and ``cost`` the all-in price of
    one contract (price plus fee). Full Kelly stakes ``(p - c) / (1 - c)`` of the
    bankroll. Zero when there is no edge.
    """
    if not (_ZERO < cost < _ONE) or bankroll <= 0 or probability <= cost:
        return _ZERO
    stake = fraction * (probability - cost) / (_ONE - cost) * bankroll
    return stake / cost


def max_affordable(room: Decimal, upper: int, cost_of: Callable[[int], Decimal]) -> int:
    """The largest count up to ``upper`` with ``cost_of(count) <= room``.

    ``cost_of`` must not decrease as the count grows.
    """
    low, high = 0, max(upper, 0)
    while low < high:
        middle = (low + high + 1) // 2
        if cost_of(middle) <= room:
            low = middle
        else:
            high = middle - 1
    return low


# --------------------------------------------------------------------- the verdict


def evaluate(intent: Intent, state: RiskState, limits: RiskLimits) -> Verdict:
    """Approve (possibly for fewer contracts) or reject ``intent``."""
    failed = _common_gates(intent, state, limits)
    if intent.action is Action.SELL:
        return _evaluate_sell(intent, state, failed)
    return _evaluate_buy(intent, state, limits, failed)


def _common_gates(intent: Intent, state: RiskState, limits: RiskLimits) -> list[str]:
    now = state.now
    failed: list[str] = []
    if state.trading_enabled is not True:
        failed.append("trading_enabled: trading is off")
    age = _age(state.intent_ts, now)
    if age is None or age > state.max_intent_age:
        failed.append(f"max_intent_age: intent from {_time(state.intent_ts)}")
    market = state.market
    if market is None or market.ticker != intent.market_ticker:
        failed.append("market_open: unknown market")
    elif market.status is not MarketStatus.OPEN:
        failed.append(f"market_open: market is {market.status.value}")
    elif market.close_time <= now:
        failed.append(f"market_open: closed at {_time(market.close_time)}")
    if state.book_received_ts is None:
        failed.append("max_book_age: no order book")
    else:
        age = _age(state.book_received_ts, now)
        if age is None or age >= limits.max_book_age:
            failed.append(f"max_book_age: order book from {_time(state.book_received_ts)}")
    if state.recent_approvals is None:
        failed.append("max_orders_per_minute: unknown")
    elif state.recent_approvals >= limits.max_orders_per_minute:
        failed.append(
            f"max_orders_per_minute: {state.recent_approvals} already approved,"
            f" limit {limits.max_orders_per_minute}"
        )
    return failed


def _evaluate_sell(intent: Intent, state: RiskState, failed: list[str]) -> Verdict:
    held = state.sellable_count
    count = 0
    if held is None:
        failed.append("held_position: unknown")
    else:
        count = min(_whole(intent.count), int(max(held, _ZERO)))
        if count < 1:
            failed.append(f"held_position: {held} {intent.side.value} contracts to sell")
    if failed:
        return Verdict(0, reasons=tuple(failed))
    notes = _shrunk(intent, count, ["held_position"])
    return Verdict(count, checks=SELL_CHECKS, notes=notes)


def _evaluate_buy(
    intent: Intent, state: RiskState, limits: RiskLimits, failed: list[str]
) -> Verdict:
    problem = _prediction_problem(intent, state)
    if problem is not None:
        failed.append(problem)
    bankroll = state.bankroll
    problem = bankroll_problem(bankroll, state.now, state.max_bankroll_age)
    if problem is not None:
        failed.append(problem)
    elif bankroll is not None:
        breach = loss_breach(bankroll, limits)
        if breach is not None:
            failed.append(breach.reason)
    price = intent.limit_price
    if not (_ZERO < price.dollars < _ONE):
        failed.append(f"limit_price: {price} is not between 0 and 1")
    if state.exposure is None or state.committed_count is None:
        failed.append("exposure: unknown")
    market = state.market
    if market is not None:
        if market.category is None:
            failed.append("max_category_exposure: market has no category")
        if market.fees is None:
            failed.append("min_edge: fee structure not supported")
    if failed:
        return Verdict(0, reasons=tuple(failed))

    # The gates above guarantee these; the assertions are for the type checker.
    assert bankroll is not None and state.prediction is not None
    assert state.exposure is not None and state.committed_count is not None
    assert market is not None and market.fees is not None
    fees = market.fees
    win = _side_probability(intent.side, state.prediction.probability)

    def cost_of(count: int) -> Decimal:
        fee = fees.total(price, count, post_only=intent.post_only)
        return price.dollars * count + fee.amount

    requested = _whole(intent.count)
    equity = bankroll.equity.amount
    unit_cost = price.dollars + fees.per_contract(price, post_only=intent.post_only)
    target = kelly_count(win, unit_cost, equity, limits.kelly_fraction)
    room = max(int(target - state.committed_count), 0)
    sizes = {"kelly_fraction": min(room, requested)}
    if sizes["kelly_fraction"] < 1:
        failed.append(
            f"kelly_fraction: target {target:.2f} contracts, already have {state.committed_count}"
        )

    exposure = state.exposure
    for name, used, cap in (
        ("max_order_cost", _ZERO, limits.max_order_cost.amount),
        ("max_market_exposure", exposure.market, limits.max_market_exposure.amount),
        ("max_event_exposure", exposure.event, limits.max_event_exposure.amount),
        ("max_category_exposure", exposure.category, limits.max_category_exposure * equity),
        ("max_total_exposure", exposure.total, limits.max_total_exposure * equity),
    ):
        sizes[name] = max_affordable(cap - used, requested, cost_of)
        if sizes[name] < 1:
            failed.append(f"{name}: {_usd(used + cost_of(1))} > {_usd(cap)}")

    count = min(requested, *sizes.values())
    # When no size fits, still say whether the edge was enough for the full order.
    edge = win - cost_of(max(count, 1)) / max(count, 1)
    edge = min(edge, intent.expected_edge.amount)
    margin = _margin(price, limits)
    if edge < margin:
        failed.append(f"min_edge: {_usd(edge)} < {_usd(margin)}")
    if failed:
        return Verdict(0, reasons=tuple(failed))
    binding = [name for name, size in sizes.items() if size == count]
    return Verdict(count, checks=BUY_CHECKS, notes=_shrunk(intent, count, binding))


def _prediction_problem(intent: Intent, state: RiskState) -> str | None:
    prediction = state.prediction
    if intent.prediction_id is None:
        return "prediction: intent names none"
    if prediction is None:
        return "prediction: not found"
    if prediction.market_ticker != intent.market_ticker:
        return "prediction: is for another market"
    if intent.model_probability not in (None, prediction.probability):
        return "prediction: probability differs from the stored one"
    if prediction.expires_at <= state.now:
        return f"prediction: expired at {_time(prediction.expires_at)}"
    if _age(prediction.as_of, state.now) is None:
        return "prediction: dated in the future"
    return None


def _side_probability(side: Side, yes: Probability) -> Decimal:
    return yes.value if side is Side.YES else yes.complement().value


def _margin(price: Price, limits: RiskLimits) -> Decimal:
    margin = limits.min_edge
    if price < limits.low_price_threshold:
        margin = margin + limits.low_price_extra_margin
    return margin.amount


def _shrunk(intent: Intent, count: int, binding: list[str]) -> tuple[str, ...]:
    requested = _whole(intent.count)
    if count == requested:
        return ()
    return (f"reduced from {requested} to {count} by {', '.join(binding)}",)


def _whole(count: Count) -> int:
    return count.floor()


def _age(then: datetime, now: datetime) -> timedelta | None:
    """Time since ``then``; None if it is in the future, which means a wrong clock."""
    age = now - then
    return None if age < -CLOCK_TOLERANCE else age


def _time(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _usd(value: Decimal) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".") if value % Decimal("0.01") else f"{value:.2f}"
