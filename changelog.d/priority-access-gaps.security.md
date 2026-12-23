- Deleting several documents at once now takes READ and DELETE on each one and
  respects locks, legal holds and ethical walls, as deleting one document does.
  It used to delete everything the user had created. When some documents are
  kept, `deleteMultipleDocuments` answers `ok: false` with the count, and the
  Documents page shows that message instead of "SUCCESS". Error messages no
  longer repeat the exception, which could name other people's files
  (`documents/document_service.py::delete_documents`).
- Starting an analysis takes READ on the analyzer, and a disabled analyzer cannot
  be started. The enrichment LLM tier takes an authority administrator on every
  surface. It was checked only in `runCorpusEnrichment`, so `startAnalysisOnDoc`
  and the agent tools `start_analysis` and `discover_authorities` allowed anyone
  who could use them to spend tokens. An unattended agent run also needs the
  installer of its action to be one (`analyzer/services/run_input.py`,
  `enrichment/services/authority_permissions.py::may_use_llm_tier`).
- A research report closes while its creator cannot read every corpus the run
  searched and the documents, analyses and extracts it cites. It used to stay
  open, with source text and titles, after access was revoked or a wall went up.
  This covers unfinished reports, and deleting a source does not open a closed
  report again (`shared/services/authorization/discovery.py::personal_reports`).
  Migration `research/0006` works out the sources of existing reports from their
  citations. It records a copy of a file in another corpus only for runs over a
  corpus group. A corpus that a past group report searched but did not cite was
  never stored, so it is not covered. Stop the workers before you migrate: a
  group report finished by a worker on the old code has no record of its sources
  and closes only with its own corpus.
- Research runs no longer save a chat. The chat repeated the text of the report
  and stayed readable after the report closed. Migration `research/0007` deletes
  the chats of past runs the way a user would, so an administrator can still
  restore one (`tasks/research_tasks.py`).
