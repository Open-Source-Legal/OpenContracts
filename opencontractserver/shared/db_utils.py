from __future__ import annotations

from functools import lru_cache

from django.db import connection
from django.db.models import QuerySet


def without_tree_walk(rows: QuerySet) -> QuerySet:
    """``rows`` for use as a permission subquery.

    A tree model's manager orders every query with a recursive walk of its
    whole table. A subquery pays for that walk and uses none of it, so the cost
    of each permission check would grow with the number of corpora.
    """
    plain = getattr(rows, "without_tree_fields", None)
    return plain() if plain else rows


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
