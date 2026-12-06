"""The database stores WP0.2 values exactly and enforces the same rules as the events."""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Connection, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, StatementError
from sqlalchemy.orm import Session

from common.db.models import (
    AuditLogRow,
    DecisionRow,
    EventRow,
    FillRow,
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    OrderbookSnapshotRow,
    OrderRow,
    PositionRow,
    PredictionRow,
    SeriesRow,
)
from common.enums import Action, DecisionOutcome, MarketStatus, Mode, OrderStatus, Side
from common.events import Book, Intent, PriceLevel
from common.money import Count, Money, Price, Probability
from tests.db.conftest import Database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
TICKER = "KXHIGHNY-26DEC01-B45.5"
CID = uuid.UUID("00000000-0000-4000-8000-0000000000c1")


@pytest.fixture
def session(migrated_db: Database) -> Iterator[Session]:
    """A session whose work is rolled back at the end of the test."""
    with migrated_db.engine.connect() as conn, conn.begin() as tx:
        yield Session(bind=conn, join_transaction_mode="create_savepoint")
        tx.rollback()


def _seed_market(session: Session) -> None:
    session.add(SeriesRow(ticker="KXHIGHNY", title="NYC high", fetched_at=NOW))
    session.flush()
    session.add(
        EventRow(
            event_ticker="KXHIGHNY-26DEC01",
            series_ticker="KXHIGHNY",
            title="NYC high on Dec 1",
            mutually_exclusive=True,
            fetched_at=NOW,
        )
    )
    session.flush()
    session.add(
        MarketRow(
            ticker=TICKER,
            event_ticker="KXHIGHNY-26DEC01",
            series_ticker="KXHIGHNY",
            title="45-46°F",
            status=MarketStatus.OPEN,
            close_time=NOW + timedelta(hours=12),
            fetched_at=NOW,
        )
    )
    session.flush()


def _seed_trade_chain(session: Session) -> tuple[uuid.UUID, uuid.UUID]:
    """Market → model version → prediction → trade decision → order. Returns ids."""
    _seed_market(session)
    session.add(ModelVersionRow(model="weather_v1", version="1", status=ModelStatus.LIVE))
    session.flush()
    prediction_id, intent_id, order_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session.add(
        PredictionRow(
            prediction_id=prediction_id,
            mode=Mode.PAPER,
            market_ticker=TICKER,
            model="weather_v1",
            model_version="1",
            probability=Probability("0.52"),
            as_of=NOW,
            expires_at=NOW + timedelta(hours=1),
            correlation_id=CID,
        )
    )
    session.flush()
    intent = Intent(
        intent_id=intent_id,
        strategy="fair_value",
        market_ticker=TICKER,
        side=Side.YES,
        action=Action.BUY,
        limit_price=Price("0.45"),
        count=Count(10),
        post_only=True,
        prediction_id=prediction_id,
        expected_edge=Money("0.05"),
        reason="edge",
    )
    session.add(
        DecisionRow(
            decision_id=uuid.uuid4(),
            mode=Mode.PAPER,
            decided_at=NOW,
            strategy="fair_value",
            market_ticker=TICKER,
            outcome=DecisionOutcome.TRADE,
            reason="edge 5c after fees",
            prediction_id=prediction_id,
            model_probability=Probability("0.52"),
            price=Price("0.45"),
            fee=Money("0.02"),
            edge=Money("0.05"),
            intent_id=intent_id,
            intent=intent.model_dump(mode="json"),  # the WP0.2 event, stored as JSON
            correlation_id=CID,
        )
    )
    session.flush()
    session.add(
        OrderRow(
            client_order_id=order_id,
            intent_id=intent_id,
            mode=Mode.PAPER,
            market_ticker=TICKER,
            side=Side.YES,
            action=Action.BUY,
            limit_price=Price("0.45"),
            count=Count(10),
            filled_count=Count(0),
            remaining_count=Count(10),
            post_only=True,
            status=OrderStatus.SUBMITTED,
            correlation_id=CID,
        )
    )
    session.flush()
    return intent_id, order_id


# --------------------------------------------------------------------- round trips


def test_values_round_trip_as_exact_wp02_types(session: Session) -> None:
    _, order_id = _seed_trade_chain(session)
    session.add(
        FillRow(
            fill_id="f-1",
            client_order_id=order_id,
            exchange_order_id="ord-1",
            mode=Mode.PAPER,
            market_ticker=TICKER,
            side=Side.YES,
            action=Action.BUY,
            price=Price("0.45"),
            count=Count(4),
            fee=Money("0.0700"),
            is_taker=False,
            exchange_ts=NOW,
            correlation_id=CID,
        )
    )
    session.add(
        PositionRow(
            mode=Mode.PAPER,
            market_ticker=TICKER,
            position=Count(4),
            average_price=Price("0.45"),
            cost_basis=Money("1.80"),
            realized_pnl=Money("-0.0001"),
            fees_paid=Money("0.07"),
            as_of=NOW,
        )
    )
    session.flush()
    session.expire_all()

    fill = session.get_one(FillRow, "f-1")
    assert fill.fee == Money("0.07") and type(fill.fee) is Money
    assert fill.price == Price("0.45") and type(fill.price) is Price
    assert fill.side is Side.YES and fill.mode is Mode.PAPER
    assert fill.exchange_ts == NOW and fill.exchange_ts.tzinfo is UTC

    position = session.get_one(PositionRow, (Mode.PAPER, TICKER))
    assert position.realized_pnl == Money("-0.0001")  # sub-cent precision survives

    decision = session.scalars(select(DecisionRow)).one()
    # The JSON column turns back into the WP0.2 event model.
    stored_intent = Intent.model_validate_json(json.dumps(decision.intent))
    assert stored_intent.limit_price == Price("0.45")


def test_book_event_stored_as_snapshot(session: Session) -> None:
    _seed_market(session)
    book = Book(
        market_ticker=TICKER,
        seq=7,
        yes_bids=(PriceLevel(price=Price("0.42"), count=Count(10)),),
        no_bids=(PriceLevel(price=Price("0.55"), count=Count(5)),),
        received_ts=NOW,
    )
    data = book.model_dump(mode="json")
    session.add(
        OrderbookSnapshotRow(
            market_ticker=book.market_ticker,
            received_ts=book.received_ts,
            seq=book.seq,
            yes_bids=data["yes_bids"],
            no_bids=data["no_bids"],
            best_yes_bid=book.best_yes_bid(),
            best_yes_ask=book.best_yes_ask(),
            best_no_bid=book.best_no_bid(),
            best_no_ask=book.best_no_ask(),
        )
    )
    session.flush()
    session.expire_all()
    row = session.scalars(select(OrderbookSnapshotRow)).one()
    assert row.best_yes_ask == Price("0.45")
    assert row.yes_bids == [{"price": "0.4200", "count": "10.00"}]


# --------------------------------------------------------------------- the database says no


def _rejects(session: Session, sql: str, params: dict[str, Any] | None = None) -> None:
    conn: Connection = session.connection()
    with pytest.raises((IntegrityError, DBAPIError)), conn.begin_nested():
        conn.execute(text(sql), params or {})


def test_rejects_out_of_range_price(session: Session) -> None:
    _seed_market(session)
    _rejects(
        session,
        "INSERT INTO orderbook_snapshots (market_ticker, received_ts, seq, yes_bids, no_bids,"
        " best_yes_bid) VALUES (:t, now(), 1, '[]', '[]', 1.5)",
        {"t": TICKER},
    )


def test_rejects_negative_fee_and_unknown_order(session: Session) -> None:
    _, order_id = _seed_trade_chain(session)
    insert = (
        "INSERT INTO fills (fill_id, client_order_id, exchange_order_id, mode, market_ticker,"
        " side, action, price, count, fee, is_taker, exchange_ts, correlation_id)"
        " VALUES ('f-x', :oid, 'o', 'paper', :t, 'yes', 'buy', 0.45, 1, :fee, true, now(), :cid)"
    )
    _rejects(session, insert, {"oid": order_id, "t": TICKER, "fee": -0.01, "cid": CID})
    _rejects(session, insert, {"oid": uuid.uuid4(), "t": TICKER, "fee": 0.01, "cid": CID})


@pytest.mark.parametrize(
    ("column", "value"),
    [("filled_count", 11), ("status", "maybe"), ("side", "up"), ("mode", "yolo")],
)
def test_rejects_bad_order_values(session: Session, column: str, value: Any) -> None:
    _, order_id = _seed_trade_chain(session)
    _rejects(
        session,
        f"UPDATE orders SET {column} = :v WHERE client_order_id = :oid",
        {"v": value, "oid": order_id},
    )


def test_rejects_closed_order_with_remaining(session: Session) -> None:
    _, order_id = _seed_trade_chain(session)
    _rejects(
        session,
        "UPDATE orders SET status = 'canceled' WHERE client_order_id = :oid",
        {"oid": order_id},
    )


def test_trade_decision_needs_intent(session: Session) -> None:
    _seed_market(session)
    _rejects(
        session,
        "INSERT INTO decisions (decision_id, mode, decided_at, strategy, market_ticker, outcome,"
        " reason, correlation_id) VALUES (:id, 'paper', now(), 's', :t, 'trade', 'r', :cid)",
        {"id": uuid.uuid4(), "t": TICKER, "cid": CID},
    )


def test_order_needs_a_recorded_intent(session: Session) -> None:
    _seed_market(session)
    _rejects(
        session,
        "INSERT INTO orders (client_order_id, intent_id, mode, market_ticker, side, action,"
        " limit_price, count, filled_count, remaining_count, post_only, status, correlation_id)"
        " VALUES (:id, :intent, 'paper', :t, 'yes', 'buy', 0.4, 1, 0, 1, true, 'submitted', :cid)",
        {"id": uuid.uuid4(), "intent": uuid.uuid4(), "t": TICKER, "cid": CID},
    )


def test_naive_datetime_is_rejected_before_reaching_the_database(session: Session) -> None:
    session.add(
        SeriesRow(ticker="KXNAIVE", title="t", fetched_at=datetime(2026, 12, 1))  # noqa: DTZ001
    )
    with pytest.raises(StatementError, match="naive datetime"):
        session.flush()


def test_float_money_is_rejected_before_reaching_the_database(session: Session) -> None:
    _seed_market(session)
    session.add(
        PositionRow(
            mode=Mode.PAPER,
            market_ticker=TICKER,
            position=Count(0),
            cost_basis=0.1,  # mypy cannot see ORM constructor types; MoneyType guards
            realized_pnl=Money.zero(),
            fees_paid=Money.zero(),
            as_of=NOW,
        )
    )
    with pytest.raises(StatementError, match="expected Money"):
        session.flush()


@pytest.mark.parametrize(
    "statement",
    ["UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log"],
)
def test_audit_log_is_append_only(session: Session, statement: str) -> None:
    session.add(AuditLogRow(actor="dashboard", action="kill_switch.trip", mode=Mode.PAPER))
    session.flush()
    _rejects(session, statement)
    assert session.scalars(select(AuditLogRow)).one().actor == "dashboard"


def test_kill_switch_row_can_be_enabled_explicitly(session: Session) -> None:
    conn = session.connection()
    conn.execute(
        text(
            "UPDATE bot_state SET trading_enabled = true, updated_by = 'test' WHERE mode = 'paper'"
        )
    )
    enabled = conn.execute(
        text("SELECT mode FROM bot_state WHERE trading_enabled ORDER BY mode")
    ).scalars()
    assert list(enabled) == ["paper"]
