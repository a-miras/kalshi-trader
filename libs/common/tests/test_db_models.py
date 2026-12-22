"""DB models without a database: table list, event coverage, and the column types."""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import BaseModel
from sqlalchemy import Float, Numeric
from sqlalchemy.dialects import postgresql

from common.db import HYPERTABLES, metadata
from common.db.types import MoneyType, PriceType, ProbabilityType, UtcDateTime
from common.events import (
    Book,
    Decision,
    Fill,
    OrderUpdate,
    Position,
    Prediction,
    PublicTrade,
    RawSignal,
    ResearchNote,
)
from common.money import Money, Price, Probability

README_TABLES = {
    "series", "events", "markets", "orderbook_snapshots", "orderbook_deltas",
    "trades_public", "raw_signals",
    "predictions", "research_notes", "decisions", "orders", "fills", "positions",
    "settlements", "pnl_daily", "model_versions", "bot_state", "audit_log",
}  # fmt: skip

DIALECT = postgresql.dialect()  # type: ignore[no-untyped-call]


def test_tables_match_readme_list() -> None:
    assert set(metadata.tables) == README_TABLES


def test_hypertable_time_column_is_part_of_primary_key() -> None:
    # TimescaleDB requires every unique key on a hypertable to include the time column.
    for table_name, column in HYPERTABLES.items():
        table = metadata.tables[table_name]
        assert column in table.primary_key.columns


# Every stored event: (payload model, table). Each payload field must have a column.
STORED_EVENTS: list[tuple[type[BaseModel], str]] = [
    (Book, "orderbook_snapshots"),
    (PublicTrade, "trades_public"),
    (RawSignal, "raw_signals"),
    (Prediction, "predictions"),
    (ResearchNote, "research_notes"),
    (Decision, "decisions"),
    (OrderUpdate, "orders"),
    (Fill, "fills"),
    (Position, "positions"),
]


@pytest.mark.parametrize(
    ("payload", "table"), STORED_EVENTS, ids=lambda x: getattr(x, "__name__", x)
)
def test_every_event_field_has_a_column(payload: type[BaseModel], table: str) -> None:
    columns = set(metadata.tables[table].columns.keys())
    missing = set(payload.model_fields) - columns
    assert not missing, f"{payload.__name__} fields with no column in {table}: {missing}"


def test_no_float_columns_anywhere() -> None:
    for table in metadata.tables.values():
        for column in table.columns:
            impl = getattr(column.type, "impl", column.type)
            assert not isinstance(impl, Float), f"{table.name}.{column.name} is a float"
            if isinstance(impl, Numeric):
                assert impl.asdecimal, f"{table.name}.{column.name} would return floats"


def test_every_price_and_probability_column_has_a_range_check() -> None:
    for table in metadata.tables.values():
        checks = {c.name for c in table.constraints if c.name}
        for column in table.columns:
            if isinstance(column.type, PriceType | ProbabilityType):
                assert f"ck_{table.name}_{column.name}_range" in checks


# --------------------------------------------------------------------- column types


def test_money_type_round_trip() -> None:
    t = MoneyType()
    assert t.process_bind_param(Money("1.2300"), DIALECT) == Decimal("1.2300")
    assert t.process_result_value(Decimal("-0.0001"), DIALECT) == Money("-0.0001")
    assert t.process_bind_param(None, DIALECT) is None
    assert t.process_result_value(None, DIALECT) is None


@pytest.mark.parametrize("bad", [0.1, Decimal("0.1"), "0.1", 1])
def test_money_type_only_accepts_money(bad: object) -> None:
    with pytest.raises(TypeError, match="expected Money"):
        MoneyType().process_bind_param(bad, DIALECT)  # type: ignore[arg-type]


def test_price_and_probability_types() -> None:
    assert PriceType().process_result_value(Decimal("0.4500"), DIALECT) == Price("0.45")
    assert ProbabilityType().process_result_value(Decimal("0.52"), DIALECT) == Probability("0.52")
    with pytest.raises(TypeError):
        PriceType().process_bind_param(Money("0.45"), DIALECT)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ProbabilityType().process_bind_param(Price("0.5"), DIALECT)  # type: ignore[arg-type]


def test_utc_datetime_rejects_naive_and_normalizes() -> None:
    t = UtcDateTime()
    with pytest.raises(ValueError, match="naive"):
        t.process_bind_param(datetime(2026, 12, 1), DIALECT)  # noqa: DTZ001
    eastern = datetime(2026, 12, 1, 6, 0, tzinfo=timezone(timedelta(hours=-5)))
    stored = t.process_bind_param(eastern, DIALECT)
    assert stored == datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    assert stored is not None and stored.tzinfo is UTC
    loaded = t.process_result_value(eastern, DIALECT)
    assert loaded is not None and loaded.tzinfo is UTC
