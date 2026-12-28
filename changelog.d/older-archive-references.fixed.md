- What an older archive says about a document that it does not identify for sure no longer
  goes to a document that only may be the right one (`tasks/import_tasks_v2.py::_import_corpus`):
  - A thread was skipped if the archive names documents by their hash but does not say which
    hash each one has (`pdf_file_hash`, now in
    `docs/architecture/corpus-export-format-spec.md`). It becomes a private one of whoever
    imports it.
  - Archives had only one of two documents that shared their file. The threads of both went
    to that one, and all metadata values were lost, also those of other documents.
  - Of two documents with the same hash, one got the folder of the other. Both now stay
    where the import files them. The article of the corpus is told apart by its path.
  - A document with two paths looks like two documents in an older archive, so it counts as
    one that is not identified.
- A document with two paths in a corpus, as older data can have, is in an archive or a fork
  only once (`tasks/export_tasks_v2.py::build_corpus_v2_zip`).
