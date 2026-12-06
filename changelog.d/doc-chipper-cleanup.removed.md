- The in-tree PDF token and image extraction that no parser calls since the
  move to Doc Chipper: `extract_pawls_tokens_from_pdf`,
  `extract_images_from_pdf`, `crop_image_from_pdf`, `find_tokens_in_bbox`,
  `find_image_tokens_in_bounds`, `has_extractable_text` and their helpers and
  module-level limits in `utils/pdf_token_extraction.py` (use
  `doc_chipper.utils.pdf_token_extraction` from a pipeline adapter), with the
  44 tests of `tests/test_pdf_token_extraction.py` that covered them; Doc
  Chipper carries those tests. The eight tests of the kept functions moved to
  `tests/test_pawls_images.py`.
- `pipeline/base/exceptions.py::DocumentThumbnailError`, which nothing raised
  or caught.
