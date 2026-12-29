- **Importing an archive into a corpus with an article no longer drops other documents
  titled `Readme.CAML`** (`opencontractserver/tasks/import_tasks_v2.py::_import_corpus`).
  The import went by title and file type, so a filed README of another corpus was left out
  with its threads and metadata values, and only an info line said so. It now leaves out
  only the document with the path of the article (`_possible_articles`). All documents with
  that title still stay out if the archive does not tell which one is the article (version 1,
  no `document_paths`, an unclear reference), and if the corpus has a description but no
  article. A warning now says so if there are several. A document with the
  `canonical_key` of the article of the corpus does not replace it either
  (`_canonical_identity_target_path`).
- **A document titled `Readme.CAML` that is filed elsewhere no longer resets the description
  of its corpus** (`opencontractserver/corpuses/signals.py::_corpus_ids_owning_caml_doc`).
  Saving one emptied the description of a corpus without an article, and replaced one that
  was changed after the article was written.
