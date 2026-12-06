"""Migration 0002: contract counts are exact decimals (ADR 0004)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.orm import Session

from common.db.models import EventRow, MarketRow, PublicTradeRow, SeriesRow
from common.enums import MarketStatus, Side
from common.money import Count, Price
from tests.db.conftest import Database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
TICKER = "KXHIGHNY-26DEC01-B45.5"


def _seed(session: Session) -> None:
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


def _trade(trade_id: str, count: Count) -> PublicTradeRow:
    return PublicTradeRow(
        trade_id=trade_id,
        exchange_ts=NOW,
        market_ticker=TICKER,
        yes_price=Price("0.36"),
        count=count,
        taker_side=Side.NO,
    )


def test_fractional_count_round_trips_exactly(migrated_db: Database) -> None:
    with Session(migrated_db.engine) as session:
        _seed(session)
        session.add(_trade("t-1", Count("136.25")))
        session.commit()
        session.expire_all()
        row = session.get_one(PublicTradeRow, ("t-1", NOW))
        assert row.count == Count("136.25") and type(row.count) is Count


def test_count_column_rejects_int_and_non_positive(migrated_db: Database) -> None:
    with Session(migrated_db.engine) as session:
        _seed(session)
        session.add(_trade("t-int", 3))  # type: ignore[arg-type]
        with pytest.raises(StatementError, match="expected Count"):
            session.flush()
        session.rollback()
        _seed(session)
        session.add(_trade("t-zero", Count(0)))
        with pytest.raises(DBAPIError, match="count_positive"):
            session.flush()


def test_downgrade_refuses_to_drop_fractions(migrated_db: Database) -> None:
    with Session(migrated_db.engine) as session:
        _seed(session)
        session.add(_trade("t-1", Count("0.50")))
        session.commit()
    with pytest.raises(DBAPIError, match="holds fractional contract counts"):
        migrated_db.downgrade("0001")


def test_downgrade_keeps_whole_counts(migrated_db: Database) -> None:
    with Session(migrated_db.engine) as session:
        _seed(session)
        session.add(_trade("t-1", Count(7)))
        session.commit()
    migrated_db.downgrade("0001")
    with migrated_db.engine.connect() as conn:
        count, data_type = conn.execute(
            text(
                "SELECT t.count, c.data_type FROM trades_public t,"
                " information_schema.columns c"
                " WHERE c.table_name = 'trades_public' AND c.column_name = 'count'"
            )
        ).one()
    assert (count, data_type) == (7, "integer")
