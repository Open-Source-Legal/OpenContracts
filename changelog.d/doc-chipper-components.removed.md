- In-tree code now in Doc Chipper: the bodies of the Gotenberg converter, the
  three thumbnailers and the PDF outline enricher,
  `opencontractserver/thumbnails/pdfs.py` (`pdf_thumbnail_from_bytes`),
  `pipeline/base/exceptions.py::is_transient_http_status` (use
  `doc_chipper.core.exceptions.is_transient_http_status`) and the constants
  only they used, `TRANSIENT_HTTP_CLIENT_ERROR_STATUSES` and
  `PDF_OUTLINE_WALK_ITEM_MULTIPLIER`.
- Their tests, which Doc Chipper carries: the five `_walk_outline` tests of
  `tests/test_pdf_outline_enricher.py`,
  `tests/test_pipeline_hardening.py::TestIsTransientHttpStatus` (3) and the
  converter and thumbnail cases of `tests/test_doc_chipper_parity.py` (3),
  which compared the in-tree code with Doc Chipper's.
- Dead thumbnail helpers: the `opencontractserver/thumbnails/` package
  (`txt.py::text_thumbnail_from_bytes` had no caller, `fallback.py` held only
  a comment) and `utils/files.py::create_text_thumbnail`, whose last callers
  were the text and DOCX thumbnailers, with `tests/test_text_thumbnails.py`
  (7); the function and the same tests live in Doc Chipper
  (`doc_chipper.utils.files`).
