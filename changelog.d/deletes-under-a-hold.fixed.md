- A legal hold on a document kept its annotations, but deleting the analysis or extract
  that made them deleted them anyway. Deleting the corpus deleted the document's
  relationships, summaries, metadata and path history. With `WALLS_ENFORCE_WALLS` on,
  deleting an analysis, extract, column, metadata field, corpus action or corpus is now
  refused while it would delete a record of a document that the person is walled off from
  deleting (`shared/services/authorization/deletion.py::reaches_a_hold`). A held corpus
  keeps the annotations and relationships in it in the same way, and a document cannot be
  deleted while a held one is linked to it. The records are found by following the
  foreign keys that the database cascades along, so a new model is covered without
  further work. Nothing is queried while walls are off.
- A legal hold on a document now also covers its metadata values and its summary in a
  corpus (`corpuses.py::document_record_error`).
