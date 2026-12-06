"""Event envelope and payload contracts."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from common.enums import (
    Action,
    DecisionOutcome,
    MarketStatus,
    Mode,
    OrderStatus,
    Side,
    Source,
    Stream,
)
from common.events import (
    EVENT_SPECS,
    Book,
    Decision,
    Envelope,
    Intent,
    IntentApproved,
    MarketStatusChanged,
    OrderUpdate,
    Payload,
    Prediction,
    PriceLevel,
    RawSignal,
    decode,
    encode,
    new_envelope,
)
from common.money import Count, Price, Probability

BookFactory = Callable[..., Book]

README_STREAMS = {
    "md.books", "md.trades", "md.status", "sig.raw", "sig.research",
    "model.predictions", "strat.intents", "strat.decisions", "risk.approved",
    "risk.rejected", "exec.orders", "exec.fills", "portfolio.positions",
    "sys.heartbeats", "sys.alerts",
}  # fmt: skip


# --------------------------------------------------------------------- registry


def test_every_readme_stream_has_an_event_type() -> None:
    assert {s.value for s in Stream} == README_STREAMS
    assert {spec.stream.value for spec in EVENT_SPECS.values()} == README_STREAMS


def test_every_order_status_has_an_event_type() -> None:
    for status in OrderStatus:
        assert EVENT_SPECS[f"order.{status.value}"].payload is OrderUpdate


def test_samples_cover_every_event_type(sample_payloads: list[Payload]) -> None:
    assert {p.event_type() for p in sample_payloads} == set(EVENT_SPECS)


# --------------------------------------------------------------------- envelope round trip


def test_encode_decode_round_trip(sample_payloads: list[Payload]) -> None:
    cid = uuid4()
    for payload in sample_payloads:
        env = new_envelope(payload, source=Source.ENGINE, mode=Mode.PAPER, correlation_id=cid)
        decoded = decode(encode(env))
        assert decoded == env
        assert type(decoded.payload) is type(payload)
        assert decoded.stream is EVENT_SPECS[env.type].stream


def test_envelope_json_matches_readme_shape(prediction: Prediction, now: datetime) -> None:
    env = new_envelope(prediction, source=Source.ENGINE, mode=Mode.PAPER, ts=now)
    data = json.loads(encode(env))
    assert set(data) == {"id", "type", "ts", "source", "mode", "correlation_id", "payload"}
    assert data["type"] == "prediction"
    assert data["ts"] == "2026-12-01T11:00:00.123000Z"
    assert data["source"] == "engine"
    assert data["mode"] == "paper"
    assert data["payload"]["probability"] == "0.5200"  # money-like values are strings


def test_new_envelope_starts_a_chain_or_continues_one(
    prediction: Prediction, intent: Intent
) -> None:
    first = new_envelope(prediction, source=Source.ENGINE, mode=Mode.PAPER)
    follow = new_envelope(
        intent, source=Source.STRATEGY, mode=Mode.PAPER, correlation_id=first.correlation_id
    )
    assert follow.correlation_id == first.correlation_id
    assert follow.id != first.id
    assert first.ts.tzinfo is UTC


def test_order_envelope_type_follows_status(sample_payloads: list[Payload]) -> None:
    [order] = [
        p for p in sample_payloads if isinstance(p, OrderUpdate) and p.status is OrderStatus.RESTING
    ]
    env = new_envelope(order, source=Source.EXECUTION, mode=Mode.DEMO)
    assert env.type == "order.resting"
    assert env.stream is Stream.EXEC_ORDERS


# --------------------------------------------------------------------- envelope validation


def _envelope(event_type: str, payload: Payload, now: datetime) -> Envelope[Payload]:
    return Envelope[Payload](
        id=uuid4(),
        type=event_type,
        ts=now,
        source=Source.ENGINE,
        mode=Mode.PAPER,
        correlation_id=uuid4(),
        payload=payload,
    )


def test_envelope_rejects_mismatched_type(prediction: Prediction, now: datetime) -> None:
    with pytest.raises(ValidationError, match="needs a Intent payload"):
        _envelope("trade.intent", prediction, now)


def test_envelope_rejects_unknown_type(prediction: Prediction, now: datetime) -> None:
    with pytest.raises(ValidationError, match="unknown event type"):
        _envelope("nope", prediction, now)


@pytest.mark.parametrize(
    "raw",
    ["not json", "[]", '{"no_type": 1}', '{"type": "nope"}', '{"type": 5}'],
)
def test_decode_rejects_garbage(raw: str) -> None:
    with pytest.raises(ValueError):
        decode(raw)


def _encoded(prediction: Prediction) -> dict[str, Any]:
    env = new_envelope(prediction, source=Source.ENGINE, mode=Mode.PAPER)
    data: dict[str, Any] = json.loads(encode(env))
    return data


def test_decode_rejects_payload_with_extra_field(prediction: Prediction) -> None:
    data = _encoded(prediction)
    data["payload"]["surprise"] = 1
    with pytest.raises(ValidationError, match="surprise"):
        decode(json.dumps(data))


def test_decode_rejects_float_money(prediction: Prediction) -> None:
    data = _encoded(prediction)
    data["payload"]["probability"] = 0.52
    with pytest.raises(ValidationError):
        decode(json.dumps(data))


# --------------------------------------------------------------------- payload rules


def _prediction(as_of: datetime, expires_at: datetime) -> Prediction:
    return Prediction(
        prediction_id=uuid4(),
        market_ticker="KXTEST",
        model="m",
        model_version="1",
        probability=Probability("0.5"),
        as_of=as_of,
        expires_at=expires_at,
    )


def test_naive_datetimes_are_rejected(now: datetime) -> None:
    naive = datetime(2026, 12, 1, 11, 0)  # noqa: DTZ001
    with pytest.raises(ValidationError, match="timezone"):
        _prediction(naive, now)


def test_datetimes_are_normalized_to_utc(now: datetime) -> None:
    eastern = timezone(timedelta(hours=-5))
    p = _prediction(datetime(2026, 12, 1, 6, 0, tzinfo=eastern), now + timedelta(hours=1))
    assert p.as_of == datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    assert p.as_of.tzinfo is UTC


def test_prediction_must_expire_after_as_of(now: datetime) -> None:
    with pytest.raises(ValidationError, match="expires_at"):
        _prediction(now, now)


def test_payloads_are_immutable_and_reject_extra_fields(prediction: Prediction) -> None:
    with pytest.raises(ValidationError):
        prediction.probability = Probability("0.9")  # type: ignore[misc]
    with pytest.raises(ValidationError, match="Extra inputs"):
        Prediction.model_validate({**prediction.model_dump(), "extra_field": 1})


@pytest.mark.parametrize(
    ("yes", "no"),
    [
        ((("0.40", 1), ("0.42", 1)), ()),  # not best-first
        ((("0.40", 1), ("0.40", 2)), ()),  # duplicate level
        ((), (("0", 1),)),  # price 0 is not a bid
        ((("1", 1),), ()),  # price 1 is not a bid
    ],
)
def test_book_rejects_bad_levels(
    book_factory: BookFactory,
    yes: tuple[tuple[str, int], ...],
    no: tuple[tuple[str, int], ...],
) -> None:
    with pytest.raises(ValidationError):
        book_factory(yes, no)


def test_book_derives_asks_from_opposite_bids(book_factory: BookFactory, now: datetime) -> None:
    book = book_factory()
    assert book.best_yes_bid() == Price("0.42")
    assert book.best_yes_ask() == Price("0.45")  # $1 - best NO bid 0.55
    assert book.best_no_ask() == Price("0.58")  # $1 - best YES bid 0.42
    assert book.age(now + timedelta(seconds=3)) == timedelta(seconds=3)
    empty = book_factory((), ())
    assert empty.best_yes_ask() is None
    assert empty.best_no_ask() is None


def test_decision_trade_needs_intent_and_skip_has_none(ticker: str) -> None:
    def decision(outcome: DecisionOutcome, intent_id: Any = None) -> Decision:
        return Decision(
            decision_id=uuid4(),
            strategy="fv",
            market_ticker=ticker,
            outcome=outcome,
            reason="r",
            intent_id=intent_id,
        )

    with pytest.raises(ValidationError, match="needs intent_id"):
        decision(DecisionOutcome.TRADE)
    with pytest.raises(ValidationError, match="must not have intent_id"):
        decision(DecisionOutcome.SKIP, uuid4())
    assert decision(DecisionOutcome.TRADE, uuid4()).outcome is DecisionOutcome.TRADE


def test_approval_cannot_exceed_requested_count(intent: Intent) -> None:
    with pytest.raises(ValidationError, match="approved_count"):
        IntentApproved(intent=intent, approved_count=Count(11), checks=())


@pytest.mark.parametrize(
    ("status", "filled", "remaining"),
    [
        (OrderStatus.RESTING, 11, 0),  # filled > count
        (OrderStatus.RESTING, 4, 7),  # remaining > count - filled
        (OrderStatus.EXECUTED, 9, 0),  # executed but not full
        (OrderStatus.CANCELED, 4, 6),  # canceled with remaining
    ],
)
def test_order_counts_are_consistent(
    ticker: str, status: OrderStatus, filled: int, remaining: int
) -> None:
    with pytest.raises(ValidationError):
        OrderUpdate(
            client_order_id=uuid4(),
            intent_id=uuid4(),
            market_ticker=ticker,
            side=Side.YES,
            action=Action.BUY,
            limit_price=Price("0.4"),
            count=Count(10),
            filled_count=Count(filled),
            remaining_count=Count(remaining),
            status=status,
        )


def test_market_result_only_when_resolved(ticker: str) -> None:
    with pytest.raises(ValidationError, match="result"):
        MarketStatusChanged(market_ticker=ticker, status=MarketStatus.OPEN, result=Side.YES)


def test_raw_signal_validity_window(now: datetime) -> None:
    with pytest.raises(ValidationError, match="valid_to"):
        RawSignal(
            signal_id=uuid4(),
            provider="nws",
            name="obs",
            subject="KNYC",
            fetched_at=now,
            valid_from=now,
            valid_to=now - timedelta(minutes=1),
            values={},
        )


@pytest.mark.parametrize("bad", ["", "has space", "x" * 129])
def test_ticker_format(book_factory: BookFactory, bad: str) -> None:
    with pytest.raises(ValidationError):
        Book.model_validate_json(
            book_factory().model_copy(update={"market_ticker": bad}).model_dump_json()
        )


# --------------------------------------------------------------------- fractional counts (ADR 0004)


def test_market_data_and_fills_keep_fractional_counts(now: datetime, ticker: str) -> None:
    book = Book(
        market_ticker=ticker,
        seq=1,
        yes_bids=(PriceLevel(price=Price("0.42"), count=Count("3.50")),),
        no_bids=(),
        received_ts=now,
    )
    assert book.yes_bids[0].count == Count("3.5")
    assert '"count":"3.50"' in book.model_dump_json()


def test_intent_count_must_be_whole(intent: Intent) -> None:
    data = intent.model_dump()
    data["count"] = Count("2.5")
    with pytest.raises(ValidationError, match="whole contracts"):
        Intent.model_validate(data)


def test_whole_order_can_be_partly_filled_by_a_fraction(ticker: str) -> None:
    order = OrderUpdate(
        client_order_id=uuid4(),
        intent_id=uuid4(),
        market_ticker=ticker,
        side=Side.YES,
        action=Action.BUY,
        limit_price=Price("0.4"),
        count=Count(10),
        filled_count=Count("2.5"),
        remaining_count=Count("7.5"),
        status=OrderStatus.RESTING,
    )
    assert order.filled_count + order.remaining_count == order.count
