- **Importing a corpus export could stop half way without an error in the UI.**
  A corpus created for an import also got a generated `Readme.CAML`. When that was
  written first, restoring the exported one's path violated
  `unique_active_path_per_corpus` and the import dropped the rest of the export:
  folders, relationships, agent settings, conversations. Such a corpus is no
  longer branded (`document_imports/services.py::import_corpus_export_for_user`),
  and a path that is in use, as when importing into a corpus with documents of its
  own, now leaves that one document where it is
  (`tasks/import_tasks_v2.py::_reconstruct_document_paths`).
