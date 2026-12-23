"""The vendor-neutral database primitives (``shared/db_portability.py``).

These run on whichever database the suite uses. The PostgreSQL assertions pin
that the portable classes still emit the pgvector / ``django.contrib.postgres``
SQL; the SQLite assertions compile against a standalone lite connection, so
both dialects are checked in one run. Executing the queries on SQLite is
covered by the lite CI job, which runs the search suites on that backend.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from unittest import mock, skipUnless

import numpy as np
from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ProjectState
from django.db.models import F, JSONField, Q
from django.db.utils import ConnectionHandler
from django.test import SimpleTestCase, TestCase

from opencontractserver.annotations.models import Annotation, Embedding, Note
from opencontractserver.documents.models import Document, DocumentPath
from opencontractserver.lite.db.functions import (
    cosine_distance,
    json_contains,
    register_functions,
    vector_norm,
)
from opencontractserver.lite.db.schema import _is_postgres_only, _sqlite_column_type
from opencontractserver.research.models import ResearchReport
from opencontractserver.shared import db_portability
from opencontractserver.shared.db_portability import (
    ArrayField,
    ArraySubquery,
    CosineDistance,
    VectorField,
    VectorNorm,
    array_to_json,
    decode_vector,
    encode_vector,
    full_text_q,
    rank_any_term_matches,
)


def _lite_connection():
    """A lite SQLite connection that is not one of the project's databases."""
    return ConnectionHandler(
        {"default": {"ENGINE": "opencontractserver.lite.db", "NAME": ":memory:"}}
    )["default"]


def _decoded(value) -> np.ndarray:
    vector = decode_vector(value)
    assert vector is not None
    return vector


def _sql(queryset, using) -> tuple[str, tuple]:
    return queryset.query.get_compiler(connection=using).as_sql()


# (document, what it may contain), compared with PostgreSQL's ``@>``.
JSON_CONTAINMENT_CASES = [
    ('[{"tool": "a", "n": 1}, {"tool": "b"}]', '[{"tool": "a"}]'),
    ('[{"tool": "a", "n": 1}, {"tool": "b"}]', '[{"tool": "b", "n": 1}]'),
    ('[{"tool": "a"}, {"tool": "b"}]', '[{"tool": "b"}, {"tool": "a"}]'),
    ('[{"tool": "a"}]', '{"tool": "a"}'),
    ('{"a": {"b": [1, 2]}, "c": null}', '{"a": {"b": [2]}}'),
    ('{"a": {"b": [1, 2]}, "c": null}', '{"c": null}'),
    ('{"a": {"b": [1, 2]}}', '{"a": {}}'),
    ('{"a": 1}', '{"a": 1, "b": 2}'),
    ("[1, 2, 3]", "[3, 1, 1]"),
    ("[1, 2, 3]", "2"),
    ("[[1, 2]]", "1"),
    ("[[1, 2]]", "[1]"),
    ("[[1, 2]]", "[[1]]"),
    ("[1]", "true"),
    ("true", "1"),
    ("1", "1.0"),
    ('"a"', '"a"'),
    ('"a"', '["a"]'),
    ("[]", "[]"),
    ("{}", "[]"),
    ("null", "null"),
]


class VectorCodecTests(SimpleTestCase):
    def test_round_trip_matches_pgvector_return_type(self):
        blob = encode_vector([0.5, -1.0, 2.25])
        assert isinstance(blob, bytes)
        self.assertEqual(len(blob), 3 * 4)  # float32
        decoded = decode_vector(blob)
        assert isinstance(decoded, np.ndarray)
        self.assertEqual(decoded.dtype, np.float32)
        self.assertEqual(decoded.tolist(), [0.5, -1.0, 2.25])

    def test_accepts_every_shape_a_caller_holds(self):
        expected = encode_vector([1.0, 2.0])
        assert expected is not None
        self.assertEqual(encode_vector(np.array([1.0, 2.0])), expected)
        self.assertEqual(encode_vector("[1,2]"), expected)  # pgvector text
        self.assertEqual(encode_vector(memoryview(expected)), expected)
        self.assertIsNone(encode_vector(None))
        self.assertIsNone(decode_vector(None))
        self.assertEqual(list(_decoded("[1, 2]")), [1.0, 2.0])
        self.assertEqual(list(_decoded("[]")), [])


class SqliteVectorFunctionTests(SimpleTestCase):
    """The SQL functions the lite backend registers, run on real SQLite."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        register_functions(self.db)
        self.addCleanup(self.db.close)

    def _distance(self, left, right) -> float:
        return self.db.execute(
            "SELECT oc_cosine_distance(?, ?)",
            (encode_vector(left), encode_vector(right)),
        ).fetchone()[0]

    def test_cosine_distance_range(self):
        self.assertAlmostEqual(self._distance([1, 0], [1, 0]), 0.0, places=6)
        self.assertAlmostEqual(self._distance([1, 0], [0, 1]), 1.0, places=6)
        self.assertAlmostEqual(self._distance([1, 0], [-1, 0]), 2.0, places=6)

    def test_unusable_vectors_yield_null_not_a_perfect_match(self):
        # pgvector returns NaN here and callers filter ``<= 2.0``; NULL fails
        # that filter the same way.
        self.assertIsNone(self._distance([0, 0], [1, 0]))  # zero norm
        self.assertIsNone(self._distance([1, 0, 0], [1, 0]))  # dimension mismatch
        self.assertIsNone(cosine_distance(None, encode_vector([1, 0])))

    def test_orders_rows_nearest_first(self):
        self.db.execute("CREATE TABLE e (id INTEGER PRIMARY KEY, v BLOB)")
        rows = {1: [0.0, 1.0], 2: [1.0, 0.1], 3: [1.0, 0.0], 4: [0.0, 0.0]}
        self.db.executemany(
            "INSERT INTO e VALUES (?, ?)",
            [(pk, encode_vector(vector)) for pk, vector in rows.items()],
        )
        query = encode_vector([1.0, 0.0])
        ordered = self.db.execute(
            "SELECT id FROM e WHERE oc_cosine_distance(v, ?) <= 2.0 "
            "ORDER BY oc_cosine_distance(v, ?)",
            (query, query),
        ).fetchall()
        self.assertEqual([pk for (pk,) in ordered], [3, 2, 1])  # zero vector dropped

    def test_reads_pgvector_text_written_by_a_historical_field(self):
        distance = cosine_distance("[1,0]", encode_vector([0, 1]))
        assert distance is not None
        self.assertAlmostEqual(distance, 1.0, places=6)

    def test_vector_norm(self):
        self.assertAlmostEqual(
            self.db.execute(
                "SELECT oc_vector_norm(?)", (encode_vector([3, 4]),)
            ).fetchone()[0],
            5.0,
            places=6,
        )
        self.assertIsNone(vector_norm(None))


class PortableFieldTests(SimpleTestCase):
    def test_models_use_the_portable_fields(self):
        self.assertIsInstance(Embedding._meta.get_field("vector_384"), VectorField)
        self.assertIsInstance(Document._meta.get_field("embedding"), VectorField)
        self.assertIsInstance(Note._meta.get_field("embedding"), VectorField)
        self.assertIsInstance(
            Annotation._meta.get_field("content_modalities"), ArrayField
        )

    def test_fields_deconstruct_as_their_postgres_parents(self):
        """The migration history must not see the subclasses as a change."""
        vector = Embedding._meta.get_field("vector_384").deconstruct()
        self.assertEqual(vector[1], "pgvector.django.vector.VectorField")
        self.assertEqual(vector[3]["dimensions"], 384)
        array = Annotation._meta.get_field("content_modalities").deconstruct()
        self.assertEqual(array[1], "django.contrib.postgres.fields.ArrayField")

    def test_vector_field_storage_follows_the_vendor(self):
        field = Embedding._meta.get_field("vector_384")
        sqlite = _lite_connection()
        stored = field.get_db_prep_value([1.0, 2.0], sqlite)
        self.assertEqual(stored, encode_vector([1.0, 2.0]))
        self.assertEqual(field.from_db_value(stored, None, sqlite).tolist(), [1.0, 2.0])

    def test_array_field_storage_follows_the_vendor(self):
        field = Annotation._meta.get_field("content_modalities")
        sqlite = _lite_connection()
        self.assertEqual(
            field.get_db_prep_value(["TEXT", "IMAGE"], sqlite), '["TEXT","IMAGE"]'
        )
        self.assertIsNone(field.get_db_prep_value(None, sqlite))
        self.assertEqual(field.from_db_value('["TEXT"]', None, sqlite), ["TEXT"])
        self.assertIsNone(field.from_db_value(None, None, sqlite))
        # No ``::varchar(20)[]`` cast on the INSERT placeholder.
        self.assertEqual(field.get_placeholder(["TEXT"], None, sqlite), "%s")


class SwappedFieldsNeedNoMigrationTests(TestCase):
    def test_autodetector_sees_no_change_on_the_swapped_fields(self):
        loader = MigrationLoader(connection)
        changes = MigrationAutodetector(
            loader.project_state(), ProjectState.from_apps(apps)
        ).changes(graph=loader.graph)
        touched = {
            (app_label, getattr(operation, "name", ""))
            for app_label, migrations in changes.items()
            for migration in migrations
            for operation in migration.operations
        }
        for app_label, field_name in (
            ("annotations", "vector_384"),
            ("annotations", "embedding"),
            ("annotations", "content_modalities"),
            ("documents", "embedding"),
            ("research", "cited_document_ids"),
        ):
            self.assertNotIn((app_label, field_name), touched)


class SqliteCompilationTests(SimpleTestCase):
    """What the portable expressions compile to on the lite backend."""

    def setUp(self):
        self.sqlite = _lite_connection()

    def test_cosine_distance_binds_the_query_vector_as_a_blob(self):
        sql, params = _sql(
            Embedding.objects.annotate(d=CosineDistance("vector_384", [1.0, 0.0])),
            self.sqlite,
        )
        self.assertIn("oc_cosine_distance(", sql)
        self.assertNotIn("<=>", sql)
        self.assertIn(encode_vector([1.0, 0.0]), params)

    def test_vector_norm_uses_the_registered_function(self):
        sql, _ = _sql(
            Embedding.objects.annotate(n=VectorNorm("vector_384")), self.sqlite
        )
        self.assertIn("oc_vector_norm(", sql)

    def test_array_contains_checks_every_member(self):
        sql, params = _sql(
            Annotation.objects.filter(content_modalities__contains=["TEXT", "IMAGE"]),
            self.sqlite,
        )
        self.assertEqual(sql.count("json_each("), 2)
        self.assertNotIn("::", sql)
        self.assertIn("TEXT", params)
        self.assertIn("IMAGE", params)

    def test_array_contains_empty_matches_everything(self):
        sql, _ = _sql(
            Annotation.objects.filter(content_modalities__contains=[]), self.sqlite
        )
        self.assertIn("1 = 1", sql)

    def test_array_overlap_looks_for_any_member(self):
        overlap = ResearchReport._base_manager.filter
        sql, params = _sql(overlap(cited_document_ids__overlap=[4, 5]), self.sqlite)
        self.assertIn("WHERE value IN (%s, %s))", sql)
        self.assertNotIn("&&", sql)
        self.assertEqual(params[-2:], (4, 5))

        sql, _ = _sql(overlap(cited_document_ids__overlap=[]), self.sqlite)
        self.assertIn("1 = 0", sql)

        rows = ArraySubquery(Document._base_manager.filter(title="x").values("pk"))
        sql, params = _sql(overlap(cited_document_ids__overlap=rows), self.sqlite)
        self.assertIn("WHERE value IN (SELECT ", sql)
        self.assertNotIn("ARRAY(", sql)
        self.assertEqual(params, ("x",))

    def test_array_exact_compares_the_stored_json(self):
        sql, params = _sql(
            Annotation.objects.filter(content_modalities=["TEXT"]), self.sqlite
        )
        self.assertNotIn("::", sql)
        self.assertIn(array_to_json(["TEXT"]), params)


@skipUnless(connection.vendor == "postgresql", "Needs PostgreSQL")
class PostgresParityTests(TestCase):
    """The original operators, next to what stands in for them."""

    def test_array_overlap_uses_the_postgres_operator(self):
        overlap = ResearchReport._base_manager.filter
        sql, params = _sql(overlap(cited_document_ids__overlap=[4, 5]), connection)
        self.assertIn('."cited_document_ids" && (ARRAY[%s, %s])::bigint[]', sql)
        self.assertEqual(params, (4, 5))

        rows = ArraySubquery(Document._base_manager.filter(title="x").values("pk"))
        sql, _ = _sql(overlap(cited_document_ids__overlap=rows), connection)
        self.assertIn('."cited_document_ids" && (ARRAY(SELECT ', sql)

    def test_json_contains_agrees_with_postgres(self):
        with connection.cursor() as cursor:
            for target, candidate in JSON_CONTAINMENT_CASES:
                with self.subTest(target=target, candidate=candidate):
                    cursor.execute("SELECT %s::jsonb @> %s::jsonb", [target, candidate])
                    self.assertEqual(
                        json_contains(target, candidate), cursor.fetchone()[0]
                    )


class SqliteFullTextCompilationTests(SimpleTestCase):
    """The SQLite branches of the full-text helpers, compiled from any suite."""

    def setUp(self):
        self.sqlite = _lite_connection()
        patcher = mock.patch.object(db_portability, "is_sqlite", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_text_q_requires_every_term_in_some_text_field(self):
        sql, params = _sql(
            Note.objects.filter(
                full_text_q("Renewal of the term", text_fields=("title", "content"))
            ),
            self.sqlite,
        )
        self.assertNotIn("plainto_tsquery", sql)
        self.assertEqual(sql.count(" LIKE "), 4)  # 2 terms x 2 fields
        self.assertIn(" AND ", sql)
        self.assertCountEqual(params, ["%renewal%", "%renewal%", "%term%", "%term%"])

    def test_full_text_q_with_only_stop_words_matches_nothing(self):
        query = full_text_q("of the", text_fields=("raw_text",))
        self.assertEqual(query, Q(pk__in=[]))

    def test_any_term_ranking_counts_matched_terms(self):
        ranked = rank_any_term_matches(
            Annotation.objects.all(), "termination notice", text_fields=("raw_text",)
        )
        sql, params = _sql(ranked, self.sqlite)
        self.assertNotIn("ts_rank", sql)
        self.assertEqual(sql.count("CASE WHEN"), 2)
        self.assertIn(" OR ", sql)
        self.assertIn("ORDER BY", sql)
        self.assertIn("%termination%", params)
        self.assertIn("%notice%", params)

    def test_any_term_ranking_with_only_stop_words_is_empty(self):
        ranked = rank_any_term_matches(
            Annotation.objects.all(), "the of", text_fields=("raw_text",)
        )
        self.assertTrue(ranked.query.is_empty())


class SqliteArrayLookupEdgeTests(SimpleTestCase):
    def test_expression_right_hand_sides_are_refused_on_sqlite(self):
        sqlite = _lite_connection()
        queryset = Annotation.objects.filter(
            content_modalities__contains=F("content_modalities")
        )
        with self.assertRaisesMessage(NotImplementedError, "plain values"):
            _sql(queryset, sqlite)

    def test_is_sqlite_reads_the_vendor_of_the_alias(self):
        self.assertEqual(db_portability.is_sqlite(), connection.vendor == "sqlite")

    def test_array_base_field_conversion_is_applied_to_stored_json(self):
        """A base field with its own from_db_value still converts each item."""
        field = ArrayField(JSONField())
        sqlite = _lite_connection()
        self.assertEqual(
            field.from_db_value('["{\\"a\\": 1}"]', None, sqlite), [{"a": 1}]
        )


class FullTextFallbackTests(SimpleTestCase):
    def test_fallback_tokens_drop_stop_words_and_duplicates(self):
        self.assertEqual(
            db_portability._fallback_tokens("The term of the Lease and THE lease"),
            ["term", "lease"],
        )
        self.assertEqual(db_portability._fallback_tokens("of the a"), [])


class PostgresSqlUnchangedTests(TestCase):
    """On PostgreSQL the portable primitives emit the original SQL."""

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL SQL shape")

    def test_cosine_distance_operator(self):
        sql, _ = _sql(
            Embedding.objects.annotate(d=CosineDistance("vector_384", [1.0, 0.0])),
            connection,
        )
        self.assertIn("<=>", sql)

    def test_vector_norm_function(self):
        sql, _ = _sql(
            Embedding.objects.annotate(n=VectorNorm("vector_384")), connection
        )
        self.assertIn("vector_norm(", sql)

    def test_array_lookups_keep_the_array_operators(self):
        sql, _ = _sql(
            Annotation.objects.filter(content_modalities__contains=["TEXT"]), connection
        )
        self.assertIn("@>", sql)

    def test_full_text_uses_tsquery(self):
        sql, _ = _sql(
            Annotation.objects.filter(full_text_q("lease", text_fields=("raw_text",))),
            connection,
        )
        self.assertIn("plainto_tsquery", sql)
        ranked, _ = _sql(
            rank_any_term_matches(
                Annotation.objects.all(), "lease term", text_fields=("raw_text",)
            ),
            connection,
        )
        self.assertIn("ts_rank", ranked)


class LiteSchemaEditorTests(SimpleTestCase):
    # The standalone lite connection is also called "default"; opening it is
    # not a query against the project's database.
    databases = {"default"}

    def test_postgres_column_types_are_rewritten(self):
        self.assertEqual(_sqlite_column_type("varchar(20)[]"), "text")
        self.assertEqual(_sqlite_column_type("vector(384)"), "blob")
        self.assertEqual(_sqlite_column_type("vector"), "blob")
        self.assertEqual(_sqlite_column_type("tsvector"), "text")
        self.assertEqual(_sqlite_column_type("varchar(20)"), "varchar(20)")

    def test_postgres_only_indexes_and_constraints_are_recognised(self):
        skipped = [i for i in Embedding._meta.indexes if _is_postgres_only(i)]
        self.assertEqual(len(skipped), 4)  # the HNSW indexes
        constraints = {
            c.name: _is_postgres_only(c) for c in DocumentPath._meta.constraints
        }
        self.assertTrue(constraints["one_corpus_per_document"])
        self.assertFalse(constraints["unique_active_path_per_corpus"])

    def test_models_with_postgres_features_build_on_sqlite(self):
        """Embedding (vectors + HNSW), Annotation (array, tsvector, GIN) and
        DocumentPath (exclusion constraint) all produce valid SQLite DDL."""
        sqlite = _lite_connection()
        editor = sqlite.schema_editor(collect_sql=True)
        with editor:
            for model in (Embedding, Annotation, DocumentPath):
                editor.create_model(model)
        ddl = "\n".join(editor.collected_sql)
        raw = sqlite3.connect(":memory:")
        self.addCleanup(raw.close)
        raw.executescript(ddl)  # raises on anything SQLite cannot parse
        self.assertNotIn("EXCLUDE", ddl)
        self.assertNotIn("hnsw", ddl.lower())
        self.assertNotIn("[]", ddl)
        self.assertIn('"vector_384" blob', ddl)
        self.assertIn('"content_modalities" text', ddl)


# Application modules allowed to import pgvector / django.contrib.postgres
# directly, and exactly which names. Everything else goes through
# shared/db_portability.py, or the lite profile's SQLite backend cannot run it.
_PORTABILITY_MODULE = "opencontractserver/shared/db_portability.py"
_DIRECT_POSTGRES_IMPORTS = {
    _PORTABILITY_MODULE: None,  # the portability layer itself
    "opencontractserver/lite/db/schema.py": None,  # recognises what to skip
    # Indexes and constraints: the lite schema editor leaves them out.
    "opencontractserver/annotations/models.py": {
        "GinIndex",
        "HnswIndex",
        "SearchVectorField",
    },
    "opencontractserver/documents/models.py": {"ExclusionConstraint"},
    "opencontractserver/research/models.py": {"GinIndex"},
    # A PostgreSQL-only diagnostic command.
    "opencontractserver/documents/management/commands/check_document_isolation.py": {
        "ArrayAgg"
    },
}
_POSTGRES_IMPORT = re.compile(
    r"^\s*from\s+(?:pgvector|django\.contrib\.postgres)[\w.]*\s+import\s+(?P<names>.+)$"
    r"|^\s*import\s+(?:pgvector|django\.contrib\.postgres)"
)


class PostgresImportsStayBehindThePortabilityLayerTests(SimpleTestCase):
    def test_no_new_direct_postgres_imports(self):
        root = Path(settings.ROOT_DIR)
        offenders = []
        for package in ("opencontractserver", "config"):
            for source in (root / package).rglob("*.py"):
                relative = source.relative_to(root).as_posix()
                if "/migrations/" in relative or "/tests/" in relative:
                    continue
                for number, line in enumerate(source.read_text().splitlines(), 1):
                    match = _POSTGRES_IMPORT.match(line)
                    if not match:
                        continue
                    allowed = _DIRECT_POSTGRES_IMPORTS.get(relative, set())
                    if allowed is None:
                        continue
                    names = {
                        name.split(" as ")[0].strip(" ()")
                        for name in (match.group("names") or "*").split(",")
                    }
                    if not names <= allowed:
                        offenders.append(f"{relative}:{number}: {line.strip()}")
        self.assertFalse(
            offenders,
            "Import the vendor-neutral equivalent from "
            f"{_PORTABILITY_MODULE} (VectorField, ArrayField, ArraySubquery, "
            "CosineDistance, VectorNorm, full_text_q, rank_any_term_matches) "
            "instead, or add one there, so the query also runs on the lite profile's SQLite "
            "backend:\n" + "\n".join(offenders),
        )
