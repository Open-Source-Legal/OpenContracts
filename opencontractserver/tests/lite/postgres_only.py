"""Tests of the main suite that cannot pass on the lite profile's SQLite.

The root ``conftest.py`` skips these when the suite runs on SQLite, so the
lite CI job can run whole modules of the main suite unmodified.
"""

# pytest node-id prefixes -> why SQLite cannot satisfy them.
POSTGRES_ONLY_TESTS: dict[str, str] = {
    "opencontractserver/tests/test_hybrid_search.py::TestSearchVectorTrigger": (
        "exercises the PostgreSQL tsvector trigger; SQLite matches text columns"
    ),
    "opencontractserver/tests/test_discover_search_graphql.py::"
    "DiscoverSearchTextArmTest::test_discover_notes_fts_stemming": (
        "stemming comes from PostgreSQL full-text search; the SQLite fallback "
        "matches substrings"
    ),
    "opencontractserver/tests/test_embedding_manager.py::"
    "EmbeddingManagerConcurrentTest": (
        "writer threads against the shared in-memory test database hit "
        "table-level locks that a file-backed WAL database does not have"
    ),
}
