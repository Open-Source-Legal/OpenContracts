"""Tests of the main suite that cannot pass on the lite profile's SQLite.

The root ``conftest.py`` skips these when the suite runs on SQLite, so the
lite CI job can run whole modules of the main suite unmodified.
"""

import sqlite3

from opencontractserver.constants.lite import LITE_WALLS_MIN_SQLITE_VERSION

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

# These enforce ethical walls, whose queries an older SQLite cannot parse
# (``lite/checks.py`` refuses to start a server that way).
if sqlite3.sqlite_version_info < LITE_WALLS_MIN_SQLITE_VERSION:
    POSTGRES_ONLY_TESTS.update(
        dict.fromkeys(
            (
                "opencontractserver/tests/research/test_research_report_access.py::"
                "ReportAccessTests",
                "opencontractserver/tests/research/test_research_run_stops.py::"
                "ResearchRunTests",
            ),
            "ethical walls need a newer SQLite",
        )
    )
