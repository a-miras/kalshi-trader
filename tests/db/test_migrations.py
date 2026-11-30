"""WP0.3 acceptance: migrations go up and down on a clean database, and match the models."""

from collections.abc import Callable

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text

from common.db import HYPERTABLES, metadata
from tests.db.conftest import EXPECTED_TABLES, Database

pytestmark = pytest.mark.integration


def test_upgrade_creates_every_readme_table(migrated_db: Database) -> None:
    assert migrated_db.tables() == EXPECTED_TABLES | {"alembic_version"}


def test_hypertables_are_partitioned_on_their_time_column(migrated_db: Database) -> None:
    with migrated_db.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT hypertable_name, column_name FROM timescaledb_information.dimensions"
                " WHERE hypertable_schema = 'public'"
            )
        )
        assert dict(rows.all()) == HYPERTABLES


def test_kill_switch_starts_disabled_in_every_mode(migrated_db: Database) -> None:
    with migrated_db.engine.connect() as conn:
        rows = conn.execute(text("SELECT mode, trading_enabled FROM bot_state ORDER BY mode"))
        assert [tuple(row) for row in rows] == [
            ("backtest", False),
            ("demo", False),
            ("live", False),
            ("paper", False),
        ]


def test_down_to_base_then_up_again(migrated_db: Database) -> None:
    migrated_db.downgrade("base")
    assert migrated_db.tables() == {"alembic_version"}
    with migrated_db.engine.connect() as conn:
        functions = conn.execute(
            text("SELECT count(*) FROM pg_proc WHERE proname = 'audit_log_append_only'")
        ).scalar_one()
        assert functions == 0

    migrated_db.upgrade("head")
    assert migrated_db.tables() == EXPECTED_TABLES | {"alembic_version"}


def test_stairway_every_migration_steps_up_and_down(empty_db: Database) -> None:
    """Apply each revision, undo it, and re-apply it, oldest first.

    Catches downgrades that don't fully undo their upgrade. Grows automatically
    as new migrations are added.
    """
    script = ScriptDirectory.from_config(empty_db.alembic_config())
    revisions = list(reversed(list(script.walk_revisions("base", "heads"))))
    assert revisions, "no migrations found"
    for rev in revisions:
        empty_db.upgrade(rev.revision)
        empty_db.downgrade(rev.down_revision or "base")  # type: ignore[arg-type]
        empty_db.upgrade(rev.revision)


def test_models_match_migrations(migrated_db: Database) -> None:
    """Alembic autogenerate must find nothing to change (same check as `alembic check`)."""
    with migrated_db.engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(context, metadata)
    assert diff == [], f"models and migrations differ; run `make revision`: {diff}"


def _constraints(engine: Engine) -> set[tuple[str, str, str]]:
    """(table, constraint name, definition) for every constraint in the public schema."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)"
                " FROM pg_constraint WHERE connamespace = 'public'::regnamespace"
                " AND conrelid::regclass::text <> 'alembic_version'"
            )
        )
        return {(table, name, definition) for table, name, definition in rows}


def test_migration_constraints_match_models(
    migrated_db: Database, db_factory: Callable[[], Database]
) -> None:
    """Autogenerate ignores CHECK constraints, so compare them directly.

    Build one database from the migrations and one straight from the models, and
    require identical keys, foreign keys, unique and CHECK constraints.
    """
    from_models = db_factory()
    metadata.create_all(from_models.engine)
    migrated, modelled = _constraints(migrated_db.engine), _constraints(from_models.engine)
    assert migrated == modelled, (
        f"only in migrations: {sorted(migrated - modelled)}; "
        f"only in models: {sorted(modelled - migrated)}"
    )
