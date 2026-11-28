# Standalone Extraction Package (`opencontracts-extract`)

`packages/opencontracts-extract/` is the fieldset extraction pipeline as a
self-contained Python package. It runs outside the Django server (no ORM,
Celery or pgvector) against any **OpenContracts-compatible API**, and writes
**one JSONL file per column** of the chosen fieldset, plus a `manifest.json`.

Usage, flags, output record shape and the Python API live in the package
README: [`packages/opencontracts-extract/README.md`](../../packages/opencontracts-extract/README.md).
This page covers how it relates to the server pipeline.

## Relationship to the server pipeline

The server's [`run_extract` → `doc_extract_query_task`](data_extraction.md)
flow persists `Datacell`s and reads documents through the ORM and vector
store. The package keeps the extraction *behaviour* and swaps the substrate:

| Concern | Server | Package |
|---|---|---|
| Orchestration | `tasks/extract_orchestrator_tasks.py::run_extract` (Celery chord) | `oc_extract/runner.py::run_extraction` (asyncio, bounded concurrency; each document loaded once for all its columns) |
| Per-cell extraction | `tasks/data_extract_tasks.py::doc_extract_query_task` | `oc_extract/engine.py::extract_column` |
| Prompt assembly | inline in `doc_extract_query_task` | `oc_extract/prompts.py::build_extraction_prompt` |
| System prompt | `PydanticAIDocumentAgent._build_structured_system_prompt` | `oc_extract/prompts.py::build_system_prompt` (names the package's tools) |
| Output types | `utils/etl.py::parse_model_or_primitive` | `oc_extract/output_types.py` (same vocabulary, plus `list[<primitive>]`) |
| `failure_mode` | `_classify_none_result` / `constants/llm.py::NONE_RESULT_*` | `oc_extract/diagnostics.py` (same strings) |
| Grounding | `utils/text_alignment.py` + `utils/extraction_grounding.py` | `oc_extract/grounding.py` (spans + annotation ids; creates nothing) |
| Retrieval | `similarity_search` over pgvector | `oc_extract/tools.py`: keyword search, hierarchy traversal and optional `semanticSearch` over an in-memory `DocumentIndex` |
| Result | `Datacell` row | `ExtractionRecord` line in `<column>.jsonl` |

Deliberate differences:

- **Committing to "absent".** The structured output is a forced
  `final_result` tool typed `Optional[<column type>]`, so an agent can commit
  to "absent" explicitly. That outcome is `status: not_found` with
  `failure_mode: agent_committed_none`, not a failure.
- **Extra failure modes.** The package adds:
  - `invalid_output`: the result tool was called, but never with a valid value;
  - `invalid_column`: bad `output_type`;
  - `document_load_failed`;
  - `exception`: provider or auth errors are reported, not hidden as a `None`.
- **Skipped columns.** Manual-entry columns, columns with a custom server-side
  `task_name`, and columns with no `query` / `match_text` are skipped. They are
  listed in the manifest.

## The API contract

A source implements `oc_extract/sources/base.py::DocumentSource`:

- fieldset;
- extract target;
- documents;
- plain text;
- annotations with `parent_id`;
- *optional* semantic search.

The GraphQL implementation, `oc_extract/sources/graphql.py`, uses only
long-standing public fields: `fieldset.fullColumnList`, `documents(inCorpusWithId:)`,
`document.allAnnotations(corpusId:)`, `document.txtExtractFile`,
`extract.fullDocumentList`, `semanticSearch`.

**Drift guard:** the package's integration tests execute those exact queries
with graphql-core against the golden SDL, `config/graphql/schema.graphql`
(`packages/opencontracts-extract/tests/fake_opencontracts.py`). The
`extract-package.yml` workflow also runs on SDL changes, so a server change
that breaks the package fails CI.

## Keeping the two in step

The package is a port, not a dependency of the server: the Django image does
not install it yet. If you change the prompt, the classification or the
grounding rules in one place, mirror the change in the other. The table above
maps each piece to its counterpart.
