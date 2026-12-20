- **PostgreSQL-specific fields and queries now go through
  `opencontractserver/shared/db_portability.py`** so they also run on the lite
  profile's SQLite backend. On PostgreSQL the SQL is unchanged and no migration
  is generated (the portable `VectorField` / `ArrayField` deconstruct as their
  pgvector / `django.contrib.postgres` parents). Affected: the vector columns in
  `annotations/models.py` and `documents/models.py`; `CosineDistance` in
  `shared/mixins.py`, `conversations/models.py` and
  `llms/vector_stores/core_relationship_vector_store.py`; `vector_norm` in
  `utils/embedding_identity.py`; full-text matching in
  `config/graphql/search_queries.py`, `config/graphql/discover_queries.py` and
  `llms/vector_stores/core_vector_stores.py::_run_fts_query`. Application code
  must not import `pgvector.django` or `django.contrib.postgres` lookups
  directly any more (`tests/test_db_portability.py`).
- **`tasks/doc_tasks.py::set_doc_lock_state`** deduplicates a document's live
  paths per corpus in Python instead of with `DISTINCT ON` (PostgreSQL-only);
  the result is the same.
- **`worker_uploads/upload_recovery.py::_admission_lock`** takes its advisory
  lock only on PostgreSQL; SQLite serializes writers itself.
- **`pipeline/parsers/warp_ingest_parser.py`**: the storage read and size guard
  moved to `read_pdf_within_limit`, shared with the in-process parser.
