- A thread about a document was skipped when an archive names documents by their hash but
  does not say which hash each one has (`pdf_file_hash`, now in
  `docs/architecture/corpus-export-format-spec.md`). It becomes a private one of whoever
  imports it (`tasks/import_tasks_v2.py::_import_corpus`).
- Of two documents with the same hash in an older archive, one got the folder of the other.
  Both now stay where the import files them
  (`tasks/import_tasks_v2.py::_reconstruct_document_paths`).
- A finished fork was marked as failed if neither the last look at the walls of its source
  nor the task that repeats it could run (`tasks/fork_tasks.py::fork_corpus`).
