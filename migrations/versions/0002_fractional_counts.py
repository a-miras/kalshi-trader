"""Contract counts become exact decimals (fractional contracts).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01

Kalshi allows fractional contract counts such as ``3.50``. Every count column
changes from INTEGER to NUMERIC(12,2) so stored data matches the exchange
exactly (docs/adr/0004-fractional-contract-counts.md). Existing whole numbers
convert without loss.

The CHECK constraints on ``orders`` compare several count columns with each
other. Postgres would rewrite them with casts while the columns change type one
at a time, so they are dropped first and recreated, unchanged, afterwards.

Downgrade converts back to INTEGER, and refuses to run if any stored count has
a fractional part, because that would silently change data.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, column, nullable)
COUNT_COLUMNS = (
    ("trades_public", "count", False),
    ("decisions", "risk_approved_count", True),
    ("orders", "count", False),
    ("orders", "filled_count", False),
    ("orders", "remaining_count", False),
    ("fills", "count", False),
    ("positions", "position", False),
    ("settlements", "yes_count", False),
    ("settlements", "no_count", False),
)

# CHECK constraints on orders that span several count columns: (name, condition).
ORDER_COUNT_CHECKS = (
    ("ck_orders_executed_is_full", "status <> 'executed' OR filled_count = count"),
    (
        "ck_orders_closed_has_no_remaining",
        "status NOT IN ('canceled', 'rejected', 'executed') OR remaining_count = 0",
    ),
    ("ck_orders_filled_within_count", "filled_count >= 0 AND filled_count <= count"),
    (
        "ck_orders_remaining_within_unfilled",
        "remaining_count >= 0 AND remaining_count <= count - filled_count",
    ),
)


def _drop_order_checks() -> None:
    for name, _ in ORDER_COUNT_CHECKS:
        op.drop_constraint(op.f(name), "orders", type_="check")


def _create_order_checks() -> None:
    for name, condition in ORDER_COUNT_CHECKS:
        op.create_check_constraint(op.f(name), "orders", condition)


def upgrade() -> None:
    _drop_order_checks()
    for table, column, nullable in COUNT_COLUMNS:
        op.alter_column(
            table,
            column,
            type_=sa.Numeric(12, 2),
            existing_type=sa.Integer(),
            existing_nullable=nullable,
            postgresql_using=f"{column}::numeric(12,2)",
        )
    _create_order_checks()


def downgrade() -> None:
    for table, column, _ in COUNT_COLUMNS:
        op.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM {table} WHERE {column} <> trunc({column})) THEN
                    RAISE EXCEPTION
                        'cannot downgrade: {table}.{column} holds fractional contract counts';
                END IF;
            END $$;
            """
        )
    _drop_order_checks()
    for table, column, nullable in COUNT_COLUMNS:
        op.alter_column(
            table,
            column,
            type_=sa.Integer(),
            existing_type=sa.Numeric(12, 2),
            existing_nullable=nullable,
            postgresql_using=f"{column}::integer",
        )
    _create_order_checks()
