- A fork of a corpus had no ethical wall, so a colleague could fork a walled corpus and
  share the copy with someone who is screened from it. The fork, and the copies of
  documents, conversations and labels that have a wall of their own, are now behind the
  same walls as the source. A legal hold stays with the original
  (`CorpusService.create_fork`, `tasks/fork_tasks.py::fork_corpus`,
  `ethical_walls.py::copy_walls`). Forks that already exist are not changed.
- Forking a corpus, or importing an archive as a new one, left a second copy of each
  document in the library of whoever did it, outside of any corpus. It is gone when the
  corpus is ready.
- A fork took every document in the new corpus for its own. Somebody who filed one of
  theirs there before the fork was ready, with the title or the content of a document of
  the source, lost its files, also in their library. A fork now touches only the documents
  that it made (`tasks/fork_tasks.py::fork_corpus`).
- A thread about a document without a file hash lost the link to it in exports and forks,
  so the copy was open to everyone who reads the corpus. Archives now name such documents
  by their file (`utils/export_v2.py::document_ref`). An import skips a conversation whose
  document is not in the archive. One from an older archive that does not name its document
  becomes a private one of whoever imports it.
- Of two documents with the same content, the one that was imported last got the threads
  and the metadata of both, also if the other one is behind a wall. If they shared their
  file, as two copies of one document do, the archive or fork had only one of them. Every
  document now has a file name of its own in the archive, and is named by it if its hash is
  not unique (`utils/export_v2.py::document_refs`). In an older archive that has several
  documents with the same hash, a thread about one of them becomes a private one of whoever
  imports it, and a metadata value is left out.
- An import that parses the documents again, which is the default for an upload, lost the
  link between a PDF and its threads, its metadata and its place in the folders, because the
  bytes of a PDF change in the export. It now goes by the hash in the archive
  (`tasks/import_tasks_v2.py::_import_corpus`).
- An archive that is imported as a new corpus keeps all its documents, also if two have the
  same `canonical_key`. Only an import into a corpus in use takes the second for a new
  version (`tasks/import_tasks_v2.py::_canonical_identity_target_path`).
