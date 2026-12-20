- **Doc Chipper is a dependency.** `requirements/base.txt` pins
  `doc-chipper[pdf,thumbnails,text]==0.2.0`, the ingestion pipeline (parsers,
  file converter, enrichers, thumbnailers) extracted from
  `opencontractserver/pipeline/` into a standalone MIT library. The in-tree
  components still run ingestion; they move onto the library one family at a
  time. `opencontractserver/tests/test_doc_chipper_parity.py` runs each
  in-tree component and its Doc Chipper counterpart on the same input and
  stubbed service response and compares the request sent and the result
  returned: text chunkers, Docxodus, Warp-Ingest, Docling (single request and
  chunked), Gotenberg and the text and PDF thumbnailers. It also checks that
  the export types in `types/dicts.py` have the same keys in both. See
  `docs/pipelines/doc_chipper.md`.
