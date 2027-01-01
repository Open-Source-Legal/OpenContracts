- **The documents of an extract go with its corpus, also when both change at once.** `updateExtract` with another
  corpus, `addDocsToExtract`, `removeDocsFromExtract`, an upload with `addToExtractId`, and an action that collects
  cells wait for each other: each locks the corpus first, and then the extract
  (`ExtractService.lock_editable`, `ExtractService.for_action`, `shared/db_utils.py::hold_row`). Documents that are added to
  an extract which has just moved are left out with the usual message, a move that finds new documents is refused, and
  an action goes on with a new extract in its corpus (`ExtractService.for_action`, which
  `tasks/corpus_tasks.py::process_corpus_action` and `corpuses/services/intelligence_setup.py` share). Publishing the
  corpus comes before or after a change of the documents, and no longer fails with it or makes it fail
  (`opencontractserver/tests/permissioning/test_rows_as_they_are_now.py::TwoChangesOfAnExtractTests`).
