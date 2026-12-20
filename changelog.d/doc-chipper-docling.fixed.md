- **A Docling setting edited in the admin GUI was ignored for large
  documents.** `tasks/chunk_tasks.py::parse_document_chunk` passed the legacy
  `parser_kwargs` straight to the chunk parse, where they overrode the stored
  component settings; the in-process path already let stored settings win
  (issue #2115). So `force_ocr`, `roll_up_groups` or `llm_enhanced_hierarchy`
  set in the GUI did not apply to a document parsed through the chord whenever
  `parser_kwargs` carried the same key.
  `pipeline/base/chunked_parser.py::BaseChunkedParser._parse_single_chunk_impl`
  now merges through `BaseParser.merge_settings_into_kwargs`, like the
  whole-document parse.
- **Zero-page PDFs no longer trigger ingestion retries.**
  `pipeline/base/chunked_parser.py::BaseChunkedParser.parse_pdf_bytes`
  identifies Doc Chipper's empty chunk plan as a permanent parsing failure.
