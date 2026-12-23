"""No table may carry two indexes that answer exactly the same queries.

Django indexes every foreign key, ``db_index`` field and unique constraint on
its own. Listing the same columns in ``Meta.indexes`` adds a second copy, which
no query needs and every write has to maintain.
"""

from django.db import connection
from django.test import TestCase

# Uniqueness is left out on purpose: a unique index serves every query that a
# plain index on the same columns would.
SAME_INDEXES = """
    SELECT i.indrelid::regclass::text, array_agg(c.relname::text ORDER BY c.relname)
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    WHERE c.relnamespace = current_schema()::regnamespace
    GROUP BY i.indrelid, c.relam, i.indkey::text, i.indclass::text,
             i.indcollation::text, i.indoption::text,
             pg_get_expr(i.indexprs, i.indrelid), pg_get_expr(i.indpred, i.indrelid)
    HAVING count(*) > 1
    ORDER BY 1, 2
"""


class DuplicateIndexTests(TestCase):
    def duplicates(self):
        with connection.cursor() as cursor:
            cursor.execute(SAME_INDEXES)
            return cursor.fetchall()

    def test_no_table_has_the_same_index_twice(self):
        self.assertEqual(
            self.duplicates(),
            [],
            "Remove the Meta.indexes entry that repeats the index of a foreign "
            "key, a db_index field or a unique constraint.",
        )

    def test_a_copy_is_recognised_and_a_different_index_is_not(self):
        with connection.cursor() as cursor:
            for name, target in (
                ("copy_of_unique_slug", "(slug)"),
                ("partial_slug", "(slug) WHERE slug <> ''"),
                ("descending_slug", "(slug DESC)"),
            ):
                cursor.execute(f"CREATE INDEX {name} ON corpuses_artifact {target}")

        self.assertEqual(
            self.duplicates(),
            [
                (
                    "corpuses_artifact",
                    ["copy_of_unique_slug", "corpuses_artifact_slug_key"],
                )
            ],
        )
