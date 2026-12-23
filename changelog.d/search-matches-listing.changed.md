- **Search now returns exactly what the caller can already list.** The
  retrieval scope (`opencontractserver/shared/services/authorization/retrieval.py`)
  was stricter than the views beside it in two ways, and both are removed:
  - **Inside a corpus, the document needed its own grant.** A reader with a
    corpus grant saw a passage in the corpus view and did not get it from a
    search or from an agent on that corpus. Corpus READ now covers the live
    documents of the corpus in search, as it does in the corpus view
    (`retrieval.source_documents`).
  - **Human annotations were searchable only by their author, or once flagged
    public.** A signed-in user's agent could not find a colleague's annotation
    in a corpus they share, although the document viewer shows it. The author
    and the `is_public` flag no longer decide anything
    (`retrieval._authored_or_published` is gone).

  What still holds: a corpus the caller cannot read yields nothing; outside a
  corpus a document needs its own grant; results of a private analysis or
  extract stay private; nothing comes from the trash or a superseded version;
  visitors searching across corpora get parser output only.

  **Impact.** Search results widen to match the corpus view for readers who
  hold a corpus grant without per-document grants. Three existing tests pinned
  the previous rule and now state the new one:
  `test_corpus_isolation_vector_store.py::test_viewer_reads_private_doc_structural_through_the_corpus`
  (was `test_viewer_excluded_from_private_doc_structural`),
  `test_django_annotation_vector_store.py::test_user_filtering` and
  `test_retrieval_evidence.py::test_a_live_copy_in_the_corpus_supports_the_hit`
  (was `test_active_and_readable_must_be_the_same_copy`).
