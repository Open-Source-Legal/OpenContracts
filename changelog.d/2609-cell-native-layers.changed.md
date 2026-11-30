- **Grounded PDF spans keep Tabula Razer's token location (#2609).**
  `utils/extraction_grounding.py::persist_grounded_spans` saves the token
  location Tabula Razer reports with each grounded span (`GroundedSpan.page` /
  `annotation_json`) instead of re-projecting it through PlasmaPDF. Bounds
  match PlasmaPDF's except on earlier pages of a multi-page span, where they
  are now tighter (PlasmaPDF pads those pages by an uncapped margin). The
  `pdf_layer` parameter is gone.
