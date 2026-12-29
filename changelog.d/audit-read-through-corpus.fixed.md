- **The audit trail no longer says "could not read" about a document that somebody reads
  through its corpus.** `refusals.py::_unreadable` knew only grants on the document itself.
  So `updateDocument`, `deleteDocument`, `createThread` and others left `read_document` for
  a reader of the corpus. The entry now names the right that was missing, such as
  `update_document`. A document behind a wall or in the trash still leaves `read_document`.
  Mutations say what they look a document up for with
  `BaseService.get_or_none(..., wanted_for=...)`.
