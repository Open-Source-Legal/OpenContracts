- The in-tree Docling REST client and chunked-parse machinery, now in Doc
  Chipper: the bodies of `pipeline/parsers/docling_parser_rest.py` and
  `pipeline/base/chunked_parser.py` (dispatch, per-chunk retry, reassembly),
  `pipeline/base/chunk_reassembler.py` (import `ChunkReassembler` from
  `doc_chipper.core.chunk_reassembler`) and `utils/pdf_splitting.py` (import
  from `doc_chipper.utils.pdf_splitting`), with the constants only they used,
  `DEFAULT_CHUNK_RETRY_LIMIT` and `MAX_CHUNK_RETRY_BACKOFF_SECONDS`.
- Their tests, which Doc Chipper carries under the same names:
  `tests/test_chunk_reassembler.py` (11), `tests/test_pdf_splitting.py` (40),
  the HTTP and image tests of `tests/test_doc_parser_docling_rest.py` (31),
  39 of the 48 tests in `tests/test_chunked_parser.py`,
  `tests/test_pipeline_hardening.py::TestDoclingParserExceptions` (4) and the
  two Docling cases of `tests/test_doc_chipper_parity.py`.
