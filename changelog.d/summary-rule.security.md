- **A document's summary has one rule for writing, whichever way it is written.**
  The GraphQL mutation took UPDATE on the corpus and, after the first version, being
  its author. The agent tool `update_document_summary` took CRUD on the document and
  only READ on the corpus, so a reader of a corpus could write what every member
  reads there, also for a document that is not in the corpus. Both now call
  `documents/services/summaries.py::DocumentSummaryService.revise`, which takes
  UPDATE on the corpus and READ on the document itself, the rule for metadata
  (`shared/services/authorization/corpuses.py::document_record_error`). Whoever
  edits the corpus can now revise a summary that someone else started.
- **Agent tools that change only a document's entry in a corpus** (summary, move,
  rename, trash) ask for the right that the service behind each asks for: UPDATE on
  the corpus, or DELETE to trash (`constants/tools.py::CORPUS_ENTRY_RIGHTS`). They
  asked for CRUD on the corpus, or on the document in an agent for one document. An
  agent for a document without a corpus no longer has `update_document_summary`:
  each corpus keeps its own summary.
- **Two people who revise a summary at the same time both succeed.** One of them got a
  database error. So did a revision that met the publication of its corpus: the two
  locked the corpus and the document in opposite order.
