- A second worker upload or ZIP import with the same labels no longer adds
  duplicates of them to the label set (`utils/importing.py::ensure_corpus_labels`).
- `UserImportType.zip` returns the link to the archive. It failed on every import
  that had one, because it read a field that does not exist.
- Importing into a corpus that already has documents keeps its preferred embedder.
  The existing embeddings would no longer have matched.
