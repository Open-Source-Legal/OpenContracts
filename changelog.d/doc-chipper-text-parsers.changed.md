- **The text and Markdown parsers run on Doc Chipper.**
  `pipeline/parsers/oc_text_parser.py::TxtParser` and
  `pipeline/parsers/oc_markdown_parser.py::MarkdownParser` keep their class
  paths, settings schema and storage reads, and delegate the parse to
  `doc_chipper` through the new adapter base
  `pipeline/base/doc_chipper.py::DocChipperParser`. The adapter passes the
  resolved `PipelineSettings` explicitly with an empty environment, keeps
  `BaseParser.parse_document`'s order in which stored settings win over call
  kwargs (issue #2115), and re-raises a Doc Chipper error as
  `DocumentParsingError` with the same `is_transient`, so `ingest_doc` still
  fails a document at once on a permanent error. Exports are unchanged; the
  parity test held the two implementations equal before the swap. See
  `docs/pipelines/doc_chipper.md`.
- **A Doc Chipper upgrade invalidates the remote ingest worker's parse
  checkpoints** for parsers that run on it.
  `scripts/remote_ingest/parsers.py::implementation_identity` adds the Doc
  Chipper release to the parser identity, because the hashed in-tree source
  files no longer contain the parse. Existing text-parser checkpoints are
  invalidated once by this change.
