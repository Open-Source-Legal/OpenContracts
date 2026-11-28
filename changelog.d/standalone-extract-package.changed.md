- **The server's extraction pipeline now imports its Django-free core from
  `opencontracts-extract`** instead of keeping a second copy. This removes
  about 870 duplicated server lines.
  - **What moved.** Prompt assembly, output-type parsing, `failure_mode`
    classification and messages, text alignment / groundable strings, the
    `<user_content>` fence and notice, the extraction budgets/vocabulary/
    grounding limits, Anthropic detection and the Responses-API model family
    are now defined once in `packages/opencontracts-extract/src/oc_extract/`.
  - **Server modules are now import paths onto the package.**
    `tasks/data_extract_tasks.py` builds its prompt and target type through
    `build_extraction_prompt` / `resolve_target_type` (via
    `_column_spec(column)`). These keep their existing public names:
    `utils/text_alignment.py`, `utils/etl.py::parse_model_or_primitive`,
    `utils/prompt_sanitization.py`, `utils/llm.py`, `constants/llm.py`,
    `constants/extraction.py`, `llms/model_factory.py::requires_responses_api`.
  - **Install.** `requirements/base.txt` lists `./packages/opencontracts-extract`.
    Both `compose/*/django/Dockerfile` build stages `COPY ./packages` beside
    `./requirements`. `config/settings/mypy.py` and `mypy.ini::mypy_path` let
    the isolated pre-commit mypy hook resolve the package. `backend.yml` runs
    the backend suite on `packages/**` changes.
  - **No existing server test was edited.** The package adopted the server's
    pinned contracts: `utils/etl` error messages, the `llm_call_log` pointer in
    failure messages, and the `_has_anchor_ngram` / `align_text_to_document`
    signatures.
  - See `docs/extract_and_retrieval/standalone_extraction.md`.
