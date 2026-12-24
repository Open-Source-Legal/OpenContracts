"""Database primitives that run on PostgreSQL and on the lite profile's SQLite.

The models and queries are written for PostgreSQL + pgvector. Everything that
has no SQLite spelling goes through this module so the rest of the codebase
stays vendor-neutral:

* ``VectorField`` / ``CosineDistance`` / ``VectorNorm`` — pgvector on
  PostgreSQL; float32 BLOBs plus the SQL functions registered by
  ``opencontractserver.lite.db`` on SQLite.
* ``ArrayField`` / ``ArraySubquery`` — a PostgreSQL array, or JSON text on
  SQLite, and the rows of a query to compare one with.
* ``full_text_q`` / ``rank_any_term_matches`` — ``tsvector`` search on
  PostgreSQL; token ``LIKE`` matching on SQLite (no stemming).
* ``PostgresRunSQL`` — raw SQL in a migration that SQLite has no use for.

On PostgreSQL every primitive compiles to exactly the SQL the pgvector /
``django.contrib.postgres`` original produces.
"""

from __future__ import annotations

import json
import operator
import re
from collections.abc import Iterable, Sequence
from functools import reduce
from typing import TYPE_CHECKING, Any

import numpy as np
from django.contrib.postgres.expressions import ArraySubquery as PostgresArraySubquery
from django.contrib.postgres.fields import ArrayField as PostgresArrayField
from django.contrib.postgres.fields import array as postgres_array
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.migrations import RunSQL
from django.db.models import Case, FloatField, Func, IntegerField, Q, Value, When
from pgvector.django import CosineDistance as PgCosineDistance
from pgvector.django import VectorField as PgVectorField

from opencontractserver.constants.search import (
    FTS_CONFIG,
    FTS_FALLBACK_MIN_TOKEN_LENGTH,
    FTS_FALLBACK_STOPWORDS,
)

SQLITE = "sqlite"
POSTGRESQL = "postgresql"

# Little-endian float32, the layout sqlite-vec also uses for its BLOB vectors.
VECTOR_BLOB_DTYPE = "<f4"


def is_sqlite(using: str | None = None) -> bool:
    """Whether the given database alias (default: ``default``) is SQLite."""
    return connections[using or DEFAULT_DB_ALIAS].vendor == SQLITE


class PostgresRunSQL(RunSQL):
    """``RunSQL`` for a statement only PostgreSQL understands or needs.

    Existing lite databases are upgraded with ``migrate``, so every new
    migration also has to run on SQLite.
    """

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == POSTGRESQL:
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == POSTGRESQL:
            super().database_backwards(app_label, schema_editor, from_state, to_state)


# --------------------------------------------------------------------------- #
# Vectors
# --------------------------------------------------------------------------- #
def encode_vector(value: Any) -> bytes | None:
    """Serialize a vector (sequence, numpy array or pgvector text) to a BLOB."""
    if value is None:
        return None
    if isinstance(value, (bytes, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        value = _parse_vector_text(value)
    return np.asarray(value, dtype=VECTOR_BLOB_DTYPE).tobytes()


def decode_vector(value: Any) -> np.ndarray | None:
    """Deserialize a stored vector into the float32 array pgvector returns."""
    if value is None or isinstance(value, np.ndarray):
        return value
    if isinstance(value, str):
        return np.asarray(_parse_vector_text(value), dtype=np.float32)
    return np.frombuffer(bytes(value), dtype=VECTOR_BLOB_DTYPE).astype(np.float32)


def _parse_vector_text(text: str) -> list[float]:
    body = text.strip()[1:-1]
    return [float(part) for part in body.split(",")] if body.strip() else []


# What the parent fields deconstruct to. Reporting these keeps the migration
# autodetector from seeing the portable subclasses as a change.
_PG_VECTOR_FIELD_PATH = f"{PgVectorField.__module__}.{PgVectorField.__qualname__}"
_PG_ARRAY_FIELD_PATH = "django.contrib.postgres.fields.ArrayField"


class VectorField(PgVectorField):
    """pgvector column that is stored as a float32 BLOB on SQLite.

    Deconstructs as the pgvector field, so the migration history neither
    knows nor cares that the model uses this subclass.
    """

    if TYPE_CHECKING:

        def __get__(self, instance: Any, owner: Any) -> Any:
            """Reading the model attribute yields the stored vector."""

        def __set__(self, instance: Any, value: Any) -> None:
            """Any vector-like value (or None) may be assigned."""

    def deconstruct(self):
        name, _path, args, kwargs = super().deconstruct()
        return name, _PG_VECTOR_FIELD_PATH, args, kwargs

    def get_db_prep_value(self, value, connection, prepared=False):
        if connection.vendor == SQLITE:
            return encode_vector(value)
        return super().get_db_prep_value(value, connection, prepared)

    def from_db_value(self, value, expression, connection):
        if connection.vendor == SQLITE:
            return decode_vector(value)
        return super().from_db_value(value, expression, connection)


class CosineDistance(PgCosineDistance):
    """``column <=> vector`` on PostgreSQL, ``oc_cosine_distance()`` on SQLite."""

    def as_sqlite(self, compiler, connection, **extra_context):
        column, query_vector = self.get_source_expressions()
        column_sql, column_params = compiler.compile(column)
        if isinstance(query_vector, Value):
            # Bind the query vector as a BLOB once, rather than have the SQL
            # function parse pgvector text for every row.
            vector_sql, vector_params = "%s", [encode_vector(query_vector.value)]
        else:
            vector_sql, vector_params = compiler.compile(query_vector)
        return (
            f"oc_cosine_distance({column_sql}, {vector_sql})",
            [*column_params, *vector_params],
        )


class VectorNorm(Func):
    """Euclidean norm of a vector column (pgvector's ``vector_norm``)."""

    function = "vector_norm"
    output_field = FloatField()

    def as_sqlite(self, compiler, connection, **extra_context):
        return super().as_sql(
            compiler, connection, function="oc_vector_norm", **extra_context
        )


# --------------------------------------------------------------------------- #
# Arrays
# --------------------------------------------------------------------------- #
class ArrayField(PostgresArrayField):
    """PostgreSQL array that is stored as JSON text on SQLite.

    Supports the lookups the codebase uses (``exact``, ``contains``,
    ``overlap``, ``isnull``). Deconstructs as the ``django.contrib.postgres`` field.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The parent installs an instance-level ``from_db_value`` when the base
        # field has one; drop it so the vendor-aware method below always runs.
        self.__dict__.pop("from_db_value", None)

    def deconstruct(self):
        name, _path, args, kwargs = super().deconstruct()
        return name, _PG_ARRAY_FIELD_PATH, args, kwargs

    def get_db_prep_value(self, value, connection, prepared=False):
        if connection.vendor == SQLITE:
            return None if value is None else array_to_json(value)
        return super().get_db_prep_value(value, connection, prepared)

    def get_placeholder(self, value, compiler, connection):
        # The parent casts every written value (``%s::varchar(20)[]``).
        if connection.vendor == SQLITE:
            return "%s"
        return super().get_placeholder(  # type: ignore[misc]
            value, compiler, connection
        )

    def from_db_value(self, value, expression, connection):
        if connection.vendor == SQLITE and isinstance(value, str):
            value = json.loads(value)
        if value is not None and hasattr(self.base_field, "from_db_value"):
            return self._from_db_value(  # type: ignore[attr-defined]
                value, expression, connection
            )
        return value


def array_to_json(values: Iterable[Any]) -> str:
    """The JSON text an array is stored as on SQLite."""
    # One canonical spelling, because ``exact`` compares the stored text.
    return json.dumps(list(values), separators=(",", ":"))


# The lookups ArrayField registers; django-stubs does not export them.
_PostgresArrayContains: Any = getattr(postgres_array, "ArrayContains")
_PostgresArrayExact: Any = getattr(postgres_array, "ArrayExact")
_PostgresArrayOverlap: Any = getattr(postgres_array, "ArrayOverlap")


class ArraySubquery(PostgresArraySubquery):
    """The rows of a one-column query, for ``ArrayField``'s ``overlap`` lookup.

    ``ARRAY(SELECT ...)`` on PostgreSQL, the bare subquery on SQLite.
    """

    def as_sqlite(self, compiler, connection, **extra_context):
        return self.as_sql(
            compiler, connection, template="(%(subquery)s)", **extra_context
        )


class _SqliteArrayLookup:
    """Keeps the Python right-hand side, which the PostgreSQL lookups wrap in
    an ``ARRAY[...]`` expression SQLite cannot compile."""

    def __init__(self, lhs, rhs):
        self._plain_rhs = list(rhs) if isinstance(rhs, (list, tuple)) else None
        super().__init__(lhs, rhs)  # type: ignore[call-arg]

    def _require_plain_rhs(self) -> list:
        if self._plain_rhs is None:
            raise NotImplementedError(
                f"{type(self).__name__} on SQLite needs a list of plain values."
            )
        return self._plain_rhs


@ArrayField.register_lookup
class ArrayContains(_SqliteArrayLookup, _PostgresArrayContains):
    def as_sqlite(self, compiler, connection):
        values = self._require_plain_rhs()
        if not values:
            return "1 = 1", []  # every array contains the empty array
        column_sql, column_params = self.process_lhs(compiler, connection)
        member = f"EXISTS (SELECT 1 FROM json_each({column_sql}) WHERE value = %s)"
        params: list = []
        for value in values:
            params.extend([*column_params, value])
        return " AND ".join([member] * len(values)), params


@ArrayField.register_lookup
class ArrayOverlap(_SqliteArrayLookup, _PostgresArrayOverlap):
    def as_sqlite(self, compiler, connection):
        params: list
        if isinstance(self.rhs, ArraySubquery):
            wanted_sql, params = compiler.compile(self.rhs)
        else:
            params = self._require_plain_rhs()
            if not params:
                return "1 = 0", []  # nothing overlaps the empty array
            wanted_sql = "({})".format(", ".join(["%s"] * len(params)))
        column_sql, column_params = self.process_lhs(compiler, connection)
        return (
            f"EXISTS (SELECT 1 FROM json_each({column_sql}) "
            f"WHERE value IN {wanted_sql})",
            [*column_params, *params],
        )


@ArrayField.register_lookup
class ArrayExact(_SqliteArrayLookup, _PostgresArrayExact):
    def as_sqlite(self, compiler, connection):
        column_sql, column_params = self.process_lhs(compiler, connection)
        return f"{column_sql} = %s", [
            *column_params,
            array_to_json(self._require_plain_rhs()),
        ]


# --------------------------------------------------------------------------- #
# Full-text search
# --------------------------------------------------------------------------- #
def search_tokens(text: str) -> list[str]:
    r"""``\w+`` tokens of a query, in order."""
    return re.findall(r"\w+", text or "")


def _fallback_tokens(text: str) -> list[str]:
    """Tokens worth a ``LIKE`` scan: PostgreSQL's ``english`` config drops stop
    words itself, the SQLite fallback has to."""
    seen: dict[str, None] = {}
    for token in search_tokens(text):
        lowered = token.lower()
        if (
            len(lowered) >= FTS_FALLBACK_MIN_TOKEN_LENGTH
            and lowered not in FTS_FALLBACK_STOPWORDS
        ):
            seen.setdefault(lowered)
    return list(seen)


def _any_field_contains(token: str, text_fields: Sequence[str]) -> Q:
    return reduce(
        operator.or_, (Q(**{f"{field}__icontains": token}) for field in text_fields)
    )


def full_text_q(
    text: str,
    *,
    text_fields: Sequence[str],
    vector_field: str = "search_vector",
    using: str | None = None,
) -> Q:
    """Rows whose text matches every term of ``text``.

    PostgreSQL: ``vector_field @@ plainto_tsquery(text)`` (stemmed).
    SQLite: every non-stop-word token is a substring of one of ``text_fields``.
    """
    if not is_sqlite(using):
        return Q(**{vector_field: SearchQuery(text, config=FTS_CONFIG)})
    tokens = _fallback_tokens(text)
    if not tokens:
        return Q(pk__in=[])
    return reduce(
        operator.and_, (_any_field_contains(token, text_fields) for token in tokens)
    )


def rank_any_term_matches(
    queryset,
    text: str,
    *,
    text_fields: Sequence[str],
    vector_field: str = "search_vector",
):
    """Filter to rows matching ANY term of ``text``, best match first.

    Annotates ``text_rank``: ``ts_rank`` on PostgreSQL, the number of distinct
    matched terms on SQLite.

    PostgreSQL's ``plainto_tsquery`` ANDs every lexeme, so a multi-concept
    natural-language question matches no single row. OR-combining per-token
    queries keeps recall while the rank still favours rows matching more
    terms; per-token ``plainto`` also elides stop words without a tsquery
    syntax error.
    """
    if is_sqlite(queryset.db):
        tokens = _fallback_tokens(text)
        if not tokens:
            return queryset.none()
        matchers = [_any_field_contains(token, text_fields) for token in tokens]
        hits = [
            Case(When(matcher, then=Value(1)), default=Value(0)) for matcher in matchers
        ]
        return (
            queryset.filter(reduce(operator.or_, matchers))
            .annotate(
                text_rank=reduce(operator.add, hits, Value(0, IntegerField())),
            )
            .order_by("-text_rank")
        )

    tokens = search_tokens(text)
    if tokens:
        search_query = reduce(
            operator.or_, (SearchQuery(token, config=FTS_CONFIG) for token in tokens)
        )
    else:
        search_query = SearchQuery(text, config=FTS_CONFIG)
    return (
        queryset.filter(**{vector_field: search_query})
        .annotate(text_rank=SearchRank(vector_field, search_query))
        .order_by("-text_rank")
    )
