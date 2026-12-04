- **PlasmaPDF 0.2.0: correct first-token offsets, multi-page bounds and the `’` fold (#2611).**
  `requirements/base.txt` (and the pre-commit mypy environment) pin
  `plasmapdf==0.2.0`, which fixes three projection bugs upstream
  (JSv4/PlasmaPDF#1):
  - **First token:** a document's first token was indexed from offset 1, so a
    span ending at offset 1 selected nothing.
  - **Multi-page bounds:** every page of a span except the last was padded by
    an uncapped 10% of its box and widened by the next page's first token.
    Every page now gets the capped margin of at most 1pt vertical and 5pt
    horizontal. This affects every caller of
    `create_opencontract_annotation_from_span`: enrichment mentions, version
    review, the exact-string and PII agent tools, and the
    `shared/decorators.py` analyzer decorators.
  - **`’` fold:** 0.1.1–0.1.3 had lost U+2019 from the look-alike fold, so
    `txt_extract_file`s ingested from January 2025 keep `’` while older ones,
    and any layer built now, fold it to `'`.
- **Text comparisons across that drift fold both sides.** The new
  `utils/span_projection.py::fold_lookalikes` (one character to one, so offsets
  are unchanged) is applied to both sides of every comparison or search between
  layer text and text from another source:
  - `enrichment/writer.py::_project_mention` / `_remap_span`: txt extract vs
    layer. A mention containing `’` no longer falls back to a span.
  - `enrichment/resolver.py::resolve_section`: txt heading vs parser
    `OC_SECTION` text.
  - `annotations/services/version_review.py::propose`: stored `raw_text` vs the
    new version. The proposal's text is taken from the new version.
  - The three exact-string agent tools above: LLM quote vs document text.
    They fold plain-text documents too, so a quote with `'` also matches `’`
    in a TXT document.
- **PAWLS handed on after building a layer keep the parser's characters.**
  `build_translation_layer` writes the fold back into each token's `text`. With
  `’` now folded, analyzer tasks (`shared/decorators.py`, sync and async)
  received `pdf_pawls_extract` with `’` replaced by `'`, and remote ingest
  (`scripts/remote_ingest/parsers.py::LocalParsers.parse`) uploaded folded
  PAWLS, while server-parsed PDFs store `’`. These sites and
  `pipeline/base/parser.py` now build the layer through
  `utils/span_projection.py::build_translation_layer_from_copy`, which leaves
  the caller's pages untouched.
- `scripts/remote_ingest/parsers.py` puts a hash of `build_translation_layer`'s
  source (and of `span_projection.py`) into the parser identity, which is part
  of the parse-checkpoint key. A run resumed across the upgrade therefore
  re-parses documents whose parse checkpoint was written under 0.1.3. This is
  expected, because the text layer changed.
