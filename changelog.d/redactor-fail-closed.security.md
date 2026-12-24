- **A failed redaction no longer delivers the original PDFs.** `PDFRedactor`
  (`opencontractserver/pipeline/post_processors/pdf_redactor.py`) caught every
  error and returned its input, so an export with one PDF that could not be
  rendered was handed out unredacted, with only a log line to show for it. Errors
  now propagate.
  - An export with post-processors of its own is no longer marked as finished, or
    announced, before they have run (`opencontractserver/tasks/export_tasks.py`).
    If one fails, the stored archive is deleted and the error is recorded on the
    export (`UserExportService.record_failure`). This also covers FUNSD exports,
    which post-processors cannot read: they now fail instead of being delivered
    unprocessed.
  - `UserExportType.file` is empty until the export is finished.
  - The export list shows a failed export as failed instead of a spinner that never
    stops (`frontend/src/components/exports/ExportItemRow.tsx`).
