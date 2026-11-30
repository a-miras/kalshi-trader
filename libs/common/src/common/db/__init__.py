"""Database models and column types (the system of record).

The schema is created and changed only by Alembic migrations in ``migrations/``.
"""

from common.db.models import HYPERTABLES, Base

metadata = Base.metadata

__all__ = ["HYPERTABLES", "Base", "metadata"]
