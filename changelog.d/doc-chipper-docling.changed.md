- **The Docling parser runs on Doc Chipper.**
  `pipeline/parsers/docling_parser_rest.py::DoclingParser` keeps its class path
  and settings schema. `pipeline/base/chunked_parser.py::BaseChunkedParser`
  keeps the Celery fan-out (`prepare_chunk_inputs`, one chunk task each,
  `reassemble_and_finalize`), scratch storage and persistence, and uses Doc
  Chipper's `plan_chunks`, `parse_chunk` and `reassemble_chunks` for the work
  itself. The in-process path delegates the whole parse. Exports are
  unchanged, and the chord path gives the same export as the in-process one
  (`tests/test_doc_chipper_chunking.py`).
- `BaseChunkedParser` is now a base for parsers backed by a Doc Chipper
  chunked parser (`chipper_class`). It no longer offers
  `_parse_single_chunk_impl` / `_post_reassemble_hook` as extension points: a
  new chunked parser is written in Doc Chipper and adapted here.
  `parse_pdf_bytes` no longer takes `user_id`.
- On the in-process path, when one chunk fails the parse now waits for chunks
  already running before raising, where it used to return at once.
- `BaseParser.merge_settings_into_kwargs` is the one place stored settings are
  merged over call kwargs.
