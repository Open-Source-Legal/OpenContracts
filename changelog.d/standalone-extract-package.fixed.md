- **Few-shot examples were glued onto the extraction query.**
  `doc_extract_query_task` appended "Here are example values…" directly after
  the column query with no separator ("…governs?Here are example values").
  `oc_extract/prompts.py::build_extraction_prompt` now puts a blank line
  between them.
- **`list[str]`-style output types now parse.**
  `docs/extract_and_retrieval/data_extraction.md` documented `list[str]` /
  `list[int]` column output types. `utils/etl.py::parse_model_or_primitive`
  rejected them ("Invalid model or primitive type"), so such columns failed
  every cell. The shared parser accepts `list[<primitive>]` at the top level
  and as a model field type. The doc's non-existent `dict` type was removed.
