- **`makemigrations --check` passes again.** The help text of
  `PipelineSettings.preferred_embedders` had changed without a migration, so
  `makemigrations` wanted to add one in every installation. `documents.0049` is that
  migration and changes no data. `opencontractserver/tests/test_missing_migrations.py`
  fails for the next one that is forgotten.
