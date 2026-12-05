- **Standalone structured data extraction with
  [Tabula Razer](https://github.com/Open-Source-Legal/tabula-razer).** Runs the fieldset extraction pipeline
  outside the Django server, against any OpenContracts-compatible API, and
  writes **one JSONL file per configured column** plus a `manifest.json`. CLI:
  `tabula-razer run --api-url … --fieldset … --corpus …|--document …|--extract …`.
  - **Same behaviour as the server.** The worker and CLI share the engine for prompt assembly (few-shot `|||` examples, fenced
    `instructions` / `must_contain_text` / `limit_to_label`, full-text
    injection for short documents), the Claude temperature-0 rule, the request
    budget, the `failure_mode` vocabulary and text-alignment grounding.
  - **Annotation index instead of ORM / pgvector.** A pydantic-ai agent works
    over an in-memory index of the document's structural and non-structural
    annotations, built from their `parent` links. Tools: keyword search,
    outline, ancestors/children, subtree text, optional server `semanticSearch`.
  - **Sources.** The GraphQL source (`oc_extract/sources/graphql.py`) uses
    `fieldset.fullColumnList`, `corpus(id) { documents }`,
    `document.allAnnotations`, `txtExtractFile` and `semanticSearch`. It
    supports JWT and API key authentication. Cross-origin text downloads use
    a credential-free path. An offline JSON bundle supports reproducible runs.
  - **GraphQL compatibility.** OpenContracts validates the client's queries
    against the served schema. The Tabula Razer repository runs the standalone
    test matrix, strict mypy, and wheel build.
