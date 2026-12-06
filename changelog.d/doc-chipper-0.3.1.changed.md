- **Doc Chipper 0.3.1** (`requirements/base.txt`, and the mypy hook in
  `.pre-commit-config.yaml`). Its chunk planner rejects a PDF with no pages
  as a permanent error, so the workaround for 0.3.0 in
  `pipeline/base/chunked_parser.py::BaseChunkedParser.parse_pdf_bytes` is
  removed. The message is now "The PDF for document N has no pages".
- `BaseChunkedParser.prepare_chunk_inputs` raises a permanent
  `DocumentParsingError` when chunks cannot be planned, like every other
  adapter path. It used to raise `ValueError`.
