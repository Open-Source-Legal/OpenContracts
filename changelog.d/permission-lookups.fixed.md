- A second worker upload or ZIP import with the same labels no longer adds
  duplicates of them to the label set, also when two run at once. A corpus without
  a label set gets one (`corpuses/services/labels.py::CorpusLabelService`).
- Approving, rejecting or correcting a cell no longer undoes what someone else
  saved in the same cell at that moment (`config/graphql/extract_mutations.py`).
- `UserImportType.zip` returns the link to the archive. It failed on every import
  that had one, because it read a field that does not exist.
- Importing into a corpus that already has documents keeps its preferred embedder.
  The existing embeddings would no longer have matched.
