- **The Gotenberg converter, the PDF, text and DOCX thumbnailers and the PDF
  outline enricher run on Doc Chipper.** Each keeps its class path, registry
  metadata and settings schema
  (`pipeline/file_converters/gotenberg_converter.py`,
  `pipeline/thumbnailers/*.py`, `pipeline/enrichers/pdf_outline_enricher.py`).
  `BaseFileConverter` still decides which extensions are converted and stores
  the converted PDF, `BaseThumbnailGenerator` still stores the icon, and
  `run_enrichers` still isolates an enricher failure. With this every in-tree
  parser, converter, thumbnailer and enricher is an adapter
  (`docs/pipelines/doc_chipper.md`).
- `pipeline/base/doc_chipper.py::DocChipperAdapter` is the shared adapter
  base (`chipper_class`, `doc_chipper_component`); `DocChipperParser` and the
  new `DocChipperThumbnailGenerator` build on it. `doc_chipper_errors` takes
  the error type to raise, so a conversion failure reaches
  `convert_document_to_pdf` as `FileConversionError` with its `is_transient`.
- The PDF outline enricher reads the stored PDF into memory before walking
  its bookmarks. It used to stream it from storage.
- `GotenbergFileConverter` no longer has `service_url` and `request_timeout`
  attributes; read them from `.settings`.
