- The author of a schema column could delete it although private extracts of other people
  use the schema, and their values went with it. `deleteColumn` now refuses if a value is
  not the author's to delete, by itself or along with its extract
  (`extracts/services/extract_service.py::ExtractService.delete_column`,
  `shared/services/authorization/deletion.py::column_reaches_beyond`).
- The app said "Column deleted" or "Analysis deleting" even if the server refused, and took
  the row off the screen. It now shows the reason and keeps the row (`ExtractDetail.tsx`,
  `ExtractDetailContent.tsx`, `FieldsetModal.tsx`, `AnalysisItem.tsx`).
