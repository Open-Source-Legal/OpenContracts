- The in-tree LlamaParse client, including
  `LlamaParseParser.ELEMENT_TYPE_MAPPING` and its conversion helpers (the
  same names exist on `doc_chipper.parsers.llamaparse_parser.LlamaParseParser`),
  and `tests/test_doc_parser_llamaparse.py`. Doc Chipper's
  `tests/unit/test_llamaparse_parser.py` carries 39 of its 40 tests under the
  same names; the fortieth, a missing document, is covered in
  `tests/test_doc_chipper_adapters.py`.
