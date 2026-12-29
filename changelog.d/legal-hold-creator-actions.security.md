- **A legal hold stops what only the creator may do.** `roles.py::owned_rows`, `own_row` and
  `authored` asked walls for READ alone, whatever was to be changed. So under a hold the
  creator could still choose moderators, issue upload tokens, change an ingestion source or a
  corpus action, and delete a label or a column. A hold that names UPDATE now stops all of
  these, also where the action takes PERMISSION. Taking back an upload token still works.
- `updateCorpusDescription` and the import of authorities no longer replace a document that a
  wall or a legal hold protects (`corpuses.py::can_replace_document`).
- An archive could attach the parser output of a document to an imported one, although a wall
  kept the importer from that document
  (`opencontractserver/utils/import_v2.py::import_structural_annotation_set`).
- The link preview of an extract respects a wall around the extract
  (`sources.py::previewed_extracts`).
