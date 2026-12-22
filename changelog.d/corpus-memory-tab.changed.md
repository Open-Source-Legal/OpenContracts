- **Shared corpus memory is no longer listed as a document of the corpus.** It
  has its own Memory tab, so "Corpus Memory" is gone from the corpus's
  documents, folders, counts, copies and exports, and from its owner's document
  library, @-mentions and upload quota. Creating it no longer runs corpus
  actions, and deleting the corpus now deletes it
  (`opencontractserver/corpuses/services/corpus_service.py::delete_corpus`).
  The text is still stored in `Corpus.memory_document`, now without a
  `DocumentPath` (`opencontractserver/agents/memory.py::_get_or_create_document`).

  **Migration notes.** `corpuses/migrations/0061_unfile_memory_documents.py`
  removes the path rows of existing memory documents and clears their
  `is_public` flag. No memory text is changed. A file that someone uploaded over
  the memory stays in the corpus, and so do copies of a memory in corpuses that
  were already forked.
