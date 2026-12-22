"""Record every order book change (ADR 0009).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22

* Adds the ``orderbook_deltas`` hypertable (1-day chunks).
* Adds ``orderbook_snapshots.origin``, and ``kalshi_env`` on
  ``orderbook_snapshots`` and ``trades_public``. They are nullable: where
  existing rows came from isn't known.
* Compresses chunks of both order book tables after 7 days. Nothing is deleted.

Downgrade decompresses ``orderbook_snapshots`` and drops the recorded changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COMPRESSED = ("orderbook_snapshots", "orderbook_deltas")


def _one_of(table: str, column: str, *values: str) -> sa.CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return sa.CheckConstraint(f"{column} IN ({allowed})", name=op.f(f"ck_{table}_{column}"))


def upgrade() -> None:
    op.create_table(
        "orderbook_deltas",
        sa.Column("market_ticker", sa.String(128), nullable=False),
        sa.Column("received_ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("exchange_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("clock", sa.BigInteger(), nullable=True),
        sa.Column("side", sa.String(3), nullable=False),
        sa.Column("price", sa.Numeric(5, 4), nullable=False),
        sa.Column("delta", sa.Numeric(12, 2), nullable=False),
        sa.Column("kalshi_env", sa.String(4), nullable=False),
        sa.CheckConstraint("seq >= 0", name=op.f("ck_orderbook_deltas_seq_non_negative")),
        sa.CheckConstraint("delta <> 0", name=op.f("ck_orderbook_deltas_delta_not_zero")),
        sa.CheckConstraint("price BETWEEN 0 AND 1", name=op.f("ck_orderbook_deltas_price_range")),
        _one_of("orderbook_deltas", "side", "yes", "no"),
        _one_of("orderbook_deltas", "kalshi_env", "demo", "prod"),
        sa.ForeignKeyConstraint(
            ["market_ticker"],
            ["markets.ticker"],
            name=op.f("fk_orderbook_deltas_market_ticker_markets"),
        ),
        sa.PrimaryKeyConstraint(
            "market_ticker", "received_ts", "seq", name=op.f("pk_orderbook_deltas")
        ),
    )
    op.create_index("ix_orderbook_deltas_received_ts", "orderbook_deltas", ["received_ts"])
    op.execute(
        "SELECT create_hypertable('orderbook_deltas', by_range('received_ts', INTERVAL '1 day'),"
        " create_default_indexes => false)"
    )

    op.add_column("orderbook_snapshots", sa.Column("origin", sa.String(8), nullable=True))
    op.create_check_constraint(
        op.f("ck_orderbook_snapshots_origin"),
        "orderbook_snapshots",
        "origin IN ('exchange', 'timer')",
    )
    for table in ("orderbook_snapshots", "trades_public"):
        op.add_column(table, sa.Column("kalshi_env", sa.String(4), nullable=True))
        op.create_check_constraint(
            op.f(f"ck_{table}_kalshi_env"), table, "kalshi_env IN ('demo', 'prod')"
        )

    for table in COMPRESSED:
        op.execute(
            f"ALTER TABLE {table} SET (timescaledb.compress,"
            " timescaledb.compress_segmentby = 'market_ticker',"
            " timescaledb.compress_orderby = 'received_ts, seq')"
        )
        op.execute(f"SELECT add_compression_policy('{table}', INTERVAL '7 days')")


def downgrade() -> None:
    op.drop_table("orderbook_deltas")  # its chunks and compression policy go with it
    op.execute("SELECT remove_compression_policy('orderbook_snapshots')")
    op.execute("SELECT decompress_chunk(c, true) FROM show_chunks('orderbook_snapshots') AS c")
    op.execute("ALTER TABLE orderbook_snapshots SET (timescaledb.compress = false)")
    for table in ("trades_public", "orderbook_snapshots"):
        op.drop_constraint(op.f(f"ck_{table}_kalshi_env"), table, type_="check")
        op.drop_column(table, "kalshi_env")
    op.drop_constraint(op.f("ck_orderbook_snapshots_origin"), "orderbook_snapshots", type_="check")
    op.drop_column("orderbook_snapshots", "origin")
