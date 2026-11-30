- **Fieldset cells read PDF layers and relationships natively (#2609).**
  `tabula-razer` is pinned to `0.1.0b2`. `extracts/services/cell_document.py::load_cell_document`
  now gives the per-cell index the document's PAWLS layer (`LayoutIndex`),
  each annotation's stored `json` position, its readable annotation
  relationships (`OC_SUBTREE_GROUP` excluded, endpoints limited to annotations
  the cell may read) and its document relationships with `data`. This fixes
  two bugs. PDFs stored with `file_type="pdf"` (`FileTypeEnum.PDF`) got no
  token grounding; the new `constants/document_processing.py::PDF_FILE_TYPES`
  check also covers `utils/span_projection.py::load_document_text_and_layer`,
  so the enrichment writer and annotation version review project onto their
  tokens too.
  Token annotations were also placed by searching for their `raw_text`, so
  repeated boilerplate resolved to the wrong occurrence. The agent gains
  `get_related_annotations` / `get_document_relationships` when the document
  has relationships, and `OC_PARENT_CHILD` rows shape the outline where
  `parent_id` is absent.
- `utils/extraction_grounding.py::persist_grounded_spans` saves the token
  location Tabula Razer reports with each grounded span (`GroundedSpan.page` /
  `annotation_json`) instead of re-projecting it through PlasmaPDF. Bounds
  match PlasmaPDF's except on earlier pages of a multi-page span, where they
  are now tighter (PlasmaPDF pads those pages by an uncapped margin). The
  `pdf_layer` parameter is gone.
