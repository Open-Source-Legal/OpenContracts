- **The LlamaParse parser runs on Doc Chipper**, pinned at `doc-chipper` 0.3.0
  (`requirements/base.txt`, mypy hook).
  `pipeline/parsers/llamaparse_parser.py::LlamaParseParser` keeps its class
  path, settings schema and storage read, and delegates the LlamaParse call,
  token extraction and annotation building. Ingestion behaves as before.
  A direct `parse_document` call now raises a transient
  `DocumentParsingError` for a missing API key, an API error or an empty
  result, where it used to return `None`; `ingest_doc` already treated a
  `None` parse as a transient failure. A missing document or stored file
  still returns `None`. The parser also accepts `component_settings=`, like
  the other parsers.
- **Images extracted by Doc Chipper are written to Django storage, under the
  configured limits.** `pipeline/base/doc_chipper.py::configure_doc_chipper`,
  called from `documents/apps.py::DocumentsConfig.ready`, registers
  `StorageImageStore` (images go to `documents/<id>/images/`, as before) and
  passes `MAX_IMAGE_SIZE_BYTES`, `MAX_TOTAL_IMAGES_SIZE_BYTES` and
  `IMAGE_EXTRACTION_GC_INTERVAL_PAGES` from Django settings. Without it Doc
  Chipper would inline every image as base64 in the PAWLs file and read its
  limits from `DOC_CHIPPER_*` environment variables.
