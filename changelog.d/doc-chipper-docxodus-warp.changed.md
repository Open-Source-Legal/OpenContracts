- **The Docxodus and Warp-Ingest parsers run on Doc Chipper.**
  `pipeline/parsers/docxodus_parser.py::DocxodusServiceParser` and
  `pipeline/parsers/warp_ingest_parser.py::WarpIngestParser` keep their class
  paths, settings schema, storage reads and their `parse_docx_bytes` /
  `parse_pdf_bytes` entry points (which the remote ingest worker calls), and
  delegate the service request to `doc_chipper` through
  `pipeline/base/doc_chipper.py::DocChipperParser.parse_bytes_with_doc_chipper`.
  Warp-Ingest still checks the stored file's size before reading it. Requests
  and exports are unchanged; the parity test held the two implementations
  equal before the swap. The parsers no longer carry `service_url`,
  `request_timeout` and similar instance attributes: configuration is the
  `Settings` schema only.
- Because these parsers now run on Doc Chipper, the remote ingest worker's
  parse checkpoints for DOCX and Warp-Ingest PDFs are invalidated once, and
  again on each Doc Chipper upgrade.
