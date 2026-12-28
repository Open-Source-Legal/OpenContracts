from __future__ import annotations

import asyncio
from functools import lru_cache

from django.db import connection
from django.db.models import QuerySet


def without_tree_walk(rows: QuerySet) -> QuerySet:
    """``rows`` without the recursive walk over the whole table of a tree model.

    Its manager adds the walk to order every query. A lookup of one row, or a
    test whether there is any, pays for it and uses none of it. Subqueries leave
    it out by themselves (``PermissionedTreeQuerySet.resolve_expression``).
    """
    if not hasattr(rows, "without_tree_fields"):
        return rows
    return rows.all().without_tree_fields()  # It changes the queryset itself.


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
