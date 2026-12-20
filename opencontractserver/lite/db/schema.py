"""Schema editor that lets the PostgreSQL-shaped models build on SQLite."""

from __future__ import annotations

import re

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.indexes import PostgresIndex
from django.db.backends.sqlite3.schema import DatabaseSchemaEditor as SQLiteSchemaEditor

from opencontractserver.shared.db_portability import array_to_json

# PostgreSQL column types with no SQLite spelling, and what stores them here.
# ``type[]`` is the only one SQLite rejects outright; the others are mapped so
# the column gets the right affinity (a ``vector(n)`` column would otherwise
# get NUMERIC affinity).
_COLUMN_TYPE_REWRITES = (
    (re.compile(r"\[\d*\]$"), "text"),  # ArrayField -> JSON text
    (re.compile(r"^vector(\(\d+\))?$"), "blob"),  # pgvector -> float32 BLOB
    (re.compile(r"^tsvector$"), "text"),  # unused; search falls back to LIKE
)


def _sqlite_column_type(column_db_type: str) -> str:
    for pattern, replacement in _COLUMN_TYPE_REWRITES:
        if pattern.search(column_db_type):
            return replacement
    return column_db_type


def _is_postgres_only(index_or_constraint) -> bool:
    """GIN / HNSW / trigram indexes and exclusion constraints have no SQLite form."""
    return isinstance(index_or_constraint, (PostgresIndex, ExclusionConstraint))


class DatabaseSchemaEditor(SQLiteSchemaEditor):
    def quote_value(self, value):
        # A historical migration adding an ArrayField hands its default over as
        # a list; the column holds the JSON text the portable field writes.
        if isinstance(value, (list, tuple)):
            value = array_to_json(value)
        return super().quote_value(value)

    def _iter_column_sql(self, column_db_type, *args, **kwargs):
        return super()._iter_column_sql(  # type: ignore[misc]
            _sqlite_column_type(column_db_type), *args, **kwargs
        )

    def table_sql(self, model):
        # table_sql() reads model._meta.constraints directly, and SQLite
        # rebuilds a table (through here) on most ALTERs, so the exclusion
        # constraint has to be hidden for the duration of the call.
        options = model._meta
        constraints = options.constraints
        options.constraints = [c for c in constraints if not _is_postgres_only(c)]
        try:
            return super().table_sql(model)
        finally:
            options.constraints = constraints

    def _model_indexes_sql(self, model):
        options = model._meta
        indexes = options.indexes
        columns = {field.name for field in options.local_fields}
        options.indexes = [
            index
            for index in indexes
            # PostgreSQL drops an index with its column. SQLite rebuilds the
            # whole table from the model state, which can still list an index
            # on a column an earlier operation in the same migration removed.
            if not _is_postgres_only(index)
            and all(name.lstrip("-") in columns for name in index.fields)
        ]
        try:
            return super()._model_indexes_sql(model)  # type: ignore[misc]
        finally:
            options.indexes = indexes

    def add_index(self, model, index, concurrently=False):
        # ``concurrently`` is what AddIndexConcurrently passes; SQLite builds
        # indexes inside the migration's transaction either way.
        if not _is_postgres_only(index):
            super().add_index(model, index)

    def remove_index(self, model, index, concurrently=False):
        if not _is_postgres_only(index):
            super().remove_index(model, index)

    def add_constraint(self, model, constraint):
        if not _is_postgres_only(constraint):
            super().add_constraint(model, constraint)

    def remove_constraint(self, model, constraint):
        if not _is_postgres_only(constraint):
            super().remove_constraint(model, constraint)
