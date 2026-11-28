- **Standalone structured data extraction package: `opencontracts-extract`**
  (`packages/opencontracts-extract/`). Runs the fieldset extraction pipeline
  outside the Django server, against any OpenContracts-compatible API, and
  writes **one JSONL file per configured column** plus a `manifest.json`. CLI:
  `oc-extract run --api-url … --fieldset … --corpus …|--document …|--extract …`.
  - **Same behaviour as the server.** It ports `doc_extract_query_task`'s
    behaviour: prompt assembly (few-shot `|||` examples, fenced
    `instructions` / `must_contain_text` / `limit_to_label`, full-text
    injection for short documents), the Claude temperature-0 rule, the request
    budget, the `failure_mode` vocabulary and text-alignment grounding.
  - **Annotation index instead of ORM / pgvector.** A pydantic-ai agent works
    over an in-memory index of the document's structural and non-structural
    annotations, built from their `parent` links. Tools: keyword search,
    outline, ancestors/children, subtree text, optional server `semanticSearch`.
  - **Sources.** The GraphQL source (`oc_extract/sources/graphql.py`) uses
    `fieldset.fullColumnList`, `documents(inCorpusWithId:)`,
    `document.allAnnotations`, `txtExtractFile` and `semanticSearch`. It
    supports Bearer/KEY/Automation auth and never sends the token to a foreign
    storage host. An offline JSON bundle source exists for reproducible runs.
  - **Drift guard.** The tests execute the client's queries with graphql-core
    against `config/graphql/schema.graphql`. The new `extract-package.yml`
    workflow (Linux/macOS/Windows × Python 3.10/3.12/3.13, strict mypy, wheel
    build) also runs on SDL changes.
  - **Server unchanged.** The server pipeline still uses its own copy. See
    `docs/extract_and_retrieval/standalone_extraction.md` for the module
    mapping to keep in step.
