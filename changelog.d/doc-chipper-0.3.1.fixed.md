- **A document that cannot be chunk-planned fails at once on a worker.**
  `tasks/doc_tasks.py::ingest_doc` plans a Docling chunk fan-out before it
  parses, outside the block that classifies parse errors. A failure there (no
  PDF, an unreadable PDF, a PDF with no pages, an invalid chunk setting)
  escaped the task: a document with no PDF was retried by the task's
  `autoretry_for`, and the others were marked failed only by the chain's
  error callback. `ingest_doc` now fails the document itself and returns the
  failed result, through the new `_fail_ingest`, as it already did when the
  parse ran in a single task.
