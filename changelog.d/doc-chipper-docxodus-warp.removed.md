- The in-tree Docxodus and Warp-Ingest REST clients, including
  `DocxodusServiceParser._normalize_response` and
  `WarpIngestParser._safe_pdf_filename` / `_extract_export` (use the same names
  on the `doc_chipper` classes) and the module constants
  `WARP_INGEST_API_KEY_HEADER` and `WARP_INGEST_RENDER_FORMAT` (import from
  `doc_chipper.parsers.warp_ingest_parser`).
- Their HTTP-behaviour tests in `tests/test_doc_parser_docxodus.py` (7) and
  `tests/test_doc_parser_warp_ingest.py` (23), which Doc Chipper carries, and
  the Docxodus and Warp-Ingest cases of `tests/test_doc_chipper_parity.py`.
