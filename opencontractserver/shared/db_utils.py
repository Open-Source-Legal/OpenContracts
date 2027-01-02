from __future__ import annotations

import asyncio
from functools import lru_cache
from typing import Any, Self

from django.db import connection
from django.db.models import Expression, QuerySet

# What a query can raise for an ID that is none.
MALFORMED_KEY = (ValueError, TypeError, OverflowError)


def without_tree_walk(rows: QuerySet) -> QuerySet:
    """``rows`` without the recursive walk over the whole table of a tree model.

    Its manager adds the walk to order every query. A lookup of one row, or a
    test whether there is any, pays for it and uses none of it. Subqueries leave
    it out by themselves (``PermissionedTreeQuerySet.resolve_expression``).
    """
    if not hasattr(rows, "without_tree_fields"):
        return rows
    return rows.all().without_tree_fields()  # It changes the queryset itself.


def lock_current(row: Any) -> Any:
    """``row`` as it is now, locked until the transaction ends.

    What somebody else has changed since it was read must not change back with the rest
    of it. Raises ``DoesNotExist`` if it is gone. Others can still refer to the row.
    """
    rows = type(row)._base_manager.select_for_update(no_key=True)
    return without_tree_walk(rows).get(pk=row.pk)


def hold_row(rows: QuerySet) -> None:
    """Lock the one row in ``rows``, if it is there, until the transaction ends.

    For a row that stands for what belongs to it, and is not read or saved here. Others
    can still refer to it.
    """
    rows = without_tree_walk(rows).select_for_update(no_key=True)
    rows.values_list("pk").first()


def in_event_loop() -> bool:
    """Whether this runs inside an event loop, where Django refuses any query."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@lru_cache(maxsize=128)
def table_has_column(db_table: str, column_name: str) -> bool:
    """Return True if the given table has the specified column in the current DB.

    Uses the database introspection API; results are cached per process.
    """
    try:
        with connection.cursor() as cursor:
            desc = connection.introspection.get_table_description(cursor, db_table)
            return any(col.name == column_name for col in desc)
    except Exception:
        # If introspection fails (e.g. table not created yet), assume column absent
        return False


class CompiledOnce(Expression):
    """A subquery that is turned into SQL once, however many queries it is a part of.

    ``rows`` select one column and take nothing from the query around them. Django copies
    a nested query for each level above it, and access rules nest the same few queries
    many times.
    """

    subquery = True

    def __init__(self, rows: QuerySet) -> None:
        super().__init__(output_field=rows.query.output_field)
        self._rows = rows
        self._sql: dict[str, tuple[str, tuple[Any, ...]]] = {}

    def copy(self) -> Self:
        return self

    def get_group_by_cols(self) -> list[Any]:
        return []  # It is the same for every row.

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        if connection.alias not in self._sql:
            nested = self._rows.query.get_compiler(connection=connection)
            sql, params = nested.as_sql()
            self._sql[connection.alias] = f"({sql})", tuple(params)
        return self._sql[connection.alias]
