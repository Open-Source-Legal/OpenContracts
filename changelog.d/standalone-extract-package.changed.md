- Production fieldset cells run through the per-cell engine in the pinned
  PyPI release `tabula-razer==0.1.0b2`. OpenContracts supplies authorized
  document text, annotations, hybrid search and model credentials. Celery
  persists the engine’s typed value, diagnostic log and evidence, including
  PDF token or text span annotations. Retried cells replace stale results
  and source links. See `docs/extract_and_retrieval/standalone_extraction.md`.
- **Extracts admit only documents a cell can read.** CreateExtract, the
  corpus-intelligence backfill and the agent `start_extract` tool add corpus
  documents under `MIN(document, corpus)` instead of corpus-as-gate.
  AddDocumentsToExtract, StartDocumentExtract, UploadDocument `addToExtractId`
  and CreateExtractIteration admit only readable documents in the extract's
  corpus; UpdateExtract refuses a corpus the extract's documents are not in.
  The rule is `extracts/services/extract_service.py::ExtractService.filter_documents_in_scope`;
  the bulk corpus adds call the same `get_corpus_documents_visible_to_user`.
  AddDocumentsToExtract reports skipped documents in `message`, which the
  extract grid now shows.
- **Refused cells settle instead of stranding the extract.** A cell whose
  creator cannot read the document in scope (at start, at save, or when
  semantic search is refused) is saved with `failure_mode=permission_denied`
  and the task returns, so `mark_extract_complete` still runs
  (`tasks/data_extract_tasks.py::doc_extract_query_task`).
- **Cell runs keep in-run history compaction.** The engine builds its own
  agent, so `llms/history_processors.py::CompactingModel` applies the in-run
  shrink to each request; long documents no longer overflow the context window.
- **Grounding spans are not evidence.** `extracts/services/cell_document.py::visible_annotations`
  excludes `is_grounding_source` rows, so one column cannot cite another's
  answer, and rows a retry unlinks are deleted once nothing references them
  (`utils/extraction_grounding.py::discard_unreferenced_grounding`).
- **Extracts finish even when a cell task raises.** Celery skips a chord's
  body when any header task fails, so an invalid column, a crash before the
  cell settled, or a custom column task left the extract running.
  `tasks/extract_orchestrator_tasks.py::dispatch_extract_cells`, used by
  `run_extract` and `process_corpus_action`, links `mark_extract_complete` as
  the body's error callback.
- **Fieldset corpus actions extract in the triggering corpus.** A
  `run_on_all_corpuses` action's extract now belongs to the corpus whose
  documents triggered it, not the action's home corpus, whose scope those
  cells could never pass. Documents the runner cannot extract there get no
  cells and a `SKIPPED` `CorpusActionExecution` with a `skip_reason`
  (`tasks/corpus_tasks.py::process_corpus_action`). The benchmark loader
  applies the same scope rule.
- **Actions on a freshly parsed document run as whoever added it.**
  `tasks/doc_tasks.py::set_doc_lock_state` ran them as the corpus owner, so a
  fieldset action skipped a collaborator's private upload. The same document,
  added already parsed, ran as its adder. Both triggers now use the
  `DocumentPath` creator. This applies to analyzer and agent actions too.
- **A corpus action's rows show in its extract.** `process_corpus_action` never
  added its documents to `Extract.documents`, and the extract grid lists rows
  for those documents only. Every row an action created was stored but hidden.
  A runner who adds rows to an action's shared extract also gets READ on it.
  The rows stay filtered by document permission.
