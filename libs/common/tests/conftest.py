"""Shared fixtures: one valid sample payload per event type."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from common.enums import (
    Action,
    AlertSeverity,
    DecisionOutcome,
    MarketStatus,
    OrderStatus,
    Side,
    Source,
)
from common.events import (
    Alert,
    Book,
    Decision,
    Fill,
    Heartbeat,
    Intent,
    IntentApproved,
    IntentRejected,
    MarketStatusChanged,
    OrderUpdate,
    Payload,
    Position,
    Prediction,
    PriceLevel,
    PublicTrade,
    RawSignal,
    ResearchNote,
)
from common.money import Count, Money, Price, Probability

NOW = datetime(2026, 12, 1, 11, 0, 0, 123000, tzinfo=UTC)
TICKER = "KXHIGHNY-26DEC01-B45.5"
ID1 = UUID("00000000-0000-4000-8000-000000000001")
ID2 = UUID("00000000-0000-4000-8000-000000000002")
ID3 = UUID("00000000-0000-4000-8000-000000000003")


def make_book(
    yes: tuple[tuple[str, int], ...] = (("0.42", 10), ("0.40", 25)),
    no: tuple[tuple[str, int], ...] = (("0.55", 5),),
) -> Book:
    return Book(
        market_ticker=TICKER,
        seq=7,
        yes_bids=tuple(PriceLevel(price=Price(p), count=Count(c)) for p, c in yes),
        no_bids=tuple(PriceLevel(price=Price(p), count=Count(c)) for p, c in no),
        exchange_ts=NOW - timedelta(milliseconds=40),
        received_ts=NOW,
    )


def make_intent() -> Intent:
    return Intent(
        intent_id=ID2,
        strategy="fair_value",
        market_ticker=TICKER,
        side=Side.YES,
        action=Action.BUY,
        limit_price=Price("0.45"),
        count=Count(10),
        post_only=True,
        prediction_id=ID1,
        model_probability=Probability("0.52"),
        expected_edge=Money("0.05"),
        reason="edge 5c after fees",
    )


def make_prediction() -> Prediction:
    return Prediction(
        prediction_id=ID1,
        market_ticker=TICKER,
        model="weather_v1",
        model_version="2026.12.01",
        probability=Probability("0.52"),
        as_of=NOW,
        expires_at=NOW + timedelta(hours=1),
    )


def make_position() -> Position:
    return Position.flat(TICKER, NOW)


def all_sample_payloads() -> list[Payload]:
    """One valid instance of every payload, covering every order status."""
    order_kwargs = {
        "client_order_id": ID3,
        "intent_id": ID2,
        "market_ticker": TICKER,
        "side": Side.YES,
        "action": Action.BUY,
        "limit_price": Price("0.45"),
        "count": Count(10),
    }
    orders = [
        OrderUpdate(
            **order_kwargs,  # type: ignore[arg-type]
            exchange_order_id=None if status is OrderStatus.SUBMITTED else "ord-1",
            filled_count=Count(10) if status is OrderStatus.EXECUTED else Count(4),
            remaining_count=Count(6)
            if status in (OrderStatus.SUBMITTED, OrderStatus.RESTING)
            else Count(0),
            status=status,
        )
        for status in OrderStatus
    ]
    return [
        make_book(),
        PublicTrade(
            market_ticker=TICKER,
            trade_id="t-1",
            yes_price=Price("0.44"),
            count=Count(3),
            taker_side=Side.NO,
            exchange_ts=NOW,
        ),
        MarketStatusChanged(market_ticker=TICKER, status=MarketStatus.SETTLED, result=Side.YES),
        RawSignal(
            signal_id=ID1,
            provider="nws",
            name="hourly_forecast",
            subject="KNYC",
            fetched_at=NOW,
            valid_from=NOW,
            valid_to=NOW + timedelta(hours=1),
            values={"temperature_f": 44.6, "periods": [1, 2], "source": "api.weather.gov"},
        ),
        ResearchNote(
            note_id=ID1,
            market_ticker=TICKER,
            probability=Probability("0.5"),
            rationale="Rules settle on the NWS climate report.",
            llm_model="haiku",
            sources=("https://www.weather.gov/",),
            cost=Money("0.0012"),
            as_of=NOW,
        ),
        make_prediction(),
        make_intent(),
        Decision(
            decision_id=ID1,
            strategy="fair_value",
            market_ticker=TICKER,
            outcome=DecisionOutcome.SKIP,
            reason="edge below margin",
            model_probability=Probability("0.46"),
            price=Price("0.45"),
            fee=Money("0.02"),
            edge=Money("-0.01"),
        ),
        IntentApproved(intent=make_intent(), approved_count=Count(5), checks=("max_order_cost",)),
        IntentRejected(intent=make_intent(), reasons=("max_event_exposure: 52.00 > 50.00",)),
        *orders,
        Fill(
            fill_id="f-1",
            client_order_id=ID3,
            exchange_order_id="ord-1",
            market_ticker=TICKER,
            side=Side.YES,
            action=Action.BUY,
            price=Price("0.45"),
            count=Count(4),
            fee=Money("0.07"),
            is_taker=False,
            exchange_ts=NOW,
        ),
        Position(
            market_ticker=TICKER,
            position=Count(-4),
            average_price=Price("0.55"),
            cost_basis=Money("2.20"),
            realized_pnl=Money("-0.35"),
            fees_paid=Money("0.07"),
            as_of=NOW,
        ),
        Heartbeat(service=Source.RISK, instance="risk-1", started_at=NOW, status="ok"),
        Alert(severity=AlertSeverity.CRITICAL, title="Kill switch tripped", message="daily loss"),
    ]


BookFactory = Callable[..., Book]


@pytest.fixture
def sample_payloads() -> list[Payload]:
    return all_sample_payloads()


@pytest.fixture
def now() -> datetime:
    return NOW


@pytest.fixture
def ticker() -> str:
    return TICKER


@pytest.fixture
def book_factory() -> BookFactory:
    return make_book


@pytest.fixture
def book() -> Book:
    return make_book()


@pytest.fixture
def intent() -> Intent:
    return make_intent()


@pytest.fixture
def prediction() -> Prediction:
    return make_prediction()


@pytest.fixture
def position() -> Position:
    return make_position()
