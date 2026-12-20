- `opencontractserver/pipeline/parsers/text_chunkers.py`, now
  `doc_chipper.parsers.text_chunkers` (import `get_chunker`,
  `register_chunker`, `BaseTextChunker`, `ChunkerSpec` and the chunk label
  constants from there), and its tests `tests/test_text_chunkers.py`, which
  Doc Chipper carries under the same test names. With it go the constants only
  it used in `constants/document_processing.py`:
  `DEFAULT_SENTENCE_CHUNKER_MODEL`, `DEFAULT_SLIDING_WINDOW_SIZE`,
  `DEFAULT_SLIDING_WINDOW_OVERLAP` and `MAX_WORD_BOUNDARY_SCAN_CHARS`.
- The text-parser case of `tests/test_doc_chipper_parity.py`, with the in-tree
  implementation it compared.
