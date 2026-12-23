"""Schema editor that lets the PostgreSQL-shaped models build on SQLite."""

from __future__ import annotations

import re

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.indexes import PostgresIndex
from django.db.backends.sqlite3.schema import DatabaseSchemaEditor as SQLiteSchemaEditor
from django.db.models import F, Func, UniqueConstraint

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


# Migrations build and drop indexes on large tables with raw SQL like this. SQLite
# has no CONCURRENTLY, and no index types other than its own.
_CONCURRENTLY = re.compile(r"\bINDEX\s+CONCURRENTLY\b", re.IGNORECASE)
_POSTGRES_INDEX_TYPE = re.compile(
    r"^\s*CREATE\s+INDEX\b.*\bUSING\s+(gin|gist|hnsw|ivfflat|brin)\b",
    re.IGNORECASE | re.DOTALL,
)


def _sqlite_column_type(column_db_type: str) -> str:
    for pattern, replacement in _COLUMN_TYPE_REWRITES:
        if pattern.search(column_db_type):
            return replacement
    return column_db_type


def _is_postgres_only(index_or_constraint) -> bool:
    """GIN / HNSW / trigram indexes and exclusion constraints have no SQLite form."""
    return isinstance(index_or_constraint, (PostgresIndex, ExclusionConstraint))


class _NullAsValue(Func):
    """The column, or a blob no column of ours holds where it is NULL."""

    function = "IFNULL"
    template = "%(function)s(%(expressions)s, x'00')"


def _portable_constraint(constraint):
    """The constraint, spelled so that SQLite enforces it too.

    ``nulls_distinct=False`` needs PostgreSQL 15; for any other database Django
    leaves the whole constraint out without a word. A unique index over
    expressions that are never NULL enforces the same rule.
    """
    if (
        not isinstance(constraint, UniqueConstraint)
        or constraint.nulls_distinct is not False
    ):
        return constraint
    return UniqueConstraint(
        *(_NullAsValue(F(name)) for name in constraint.fields),
        name=constraint.name,
        condition=constraint.condition,
    )


class DatabaseSchemaEditor(SQLiteSchemaEditor):
    def execute(self, sql, params=()):
        if isinstance(sql, str):
            sql = _CONCURRENTLY.sub("INDEX", sql)
            if _POSTGRES_INDEX_TYPE.match(sql):
                return
        super().execute(sql, params)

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
        # rebuilds a table (through here) on most ALTERs, so the constraints
        # have to be swapped for the duration of the call.
        options = model._meta
        constraints = options.constraints
        options.constraints = [
            _portable_constraint(c) for c in constraints if not _is_postgres_only(c)
        ]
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
            super().add_constraint(model, _portable_constraint(constraint))

    def remove_constraint(self, model, constraint):
        if not _is_postgres_only(constraint):
            super().remove_constraint(model, _portable_constraint(constraint))
