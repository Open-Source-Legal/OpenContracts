- **Saving a row writes what the change is about.** `updateDocument` and the other mutations that go through
  `config/graphql/core/mutations.py` lock and change the current row (`shared/db_utils.py::lock_current`), and so does
  `updateExtract` (`ExtractService.lock_editable`), whose fieldset has to go with its corpus. `startExtract`, the
  parser, thumbnails, generated logos, exports, and the jobs that run, publish and delete analyses and extracts save
  only the columns they set (`opencontractserver/tests/permissioning/test_rows_as_they_are_now.py`).
