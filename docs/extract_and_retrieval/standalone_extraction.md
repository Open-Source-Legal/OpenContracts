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
store. **It imports its Django-free extraction core from this package**, so a
server cell and a standalone run build the same prompt, parse the same output
types and report the same `failure_mode`. What differs is the substrate.

**Shared core** — defined once in the package. The server modules in the
right-hand column are thin import paths onto it.

| Piece | Package (owner) | Server import path |
|---|---|---|
| Prompt assembly (query / `match_text`, `\|\|\|` few-shot, fenced constraints, full-text injection) | `oc_extract/prompts.py::build_extraction_prompt` | used by `tasks/data_extract_tasks.py::doc_extract_query_task` |
| `<user_content>` fence + `UNTRUSTED_CONTENT_NOTICE` | `oc_extract/prompts.py` | `utils/prompt_sanitization.py` |
| Output types | `oc_extract/output_types.py` | `utils/etl.py::parse_model_or_primitive` |
| `failure_mode` classification + messages | `oc_extract/diagnostics.py` | `_classify_none_result` / `_failure_message_for_classification` in `data_extract_tasks.py` |
| Text alignment + groundable strings | `oc_extract/grounding.py` | `utils/text_alignment.py`, `utils/extraction_grounding.py` |
| Budgets, retries, vocabulary, grounding limits | `oc_extract/constants.py` | `constants/llm.py`, `constants/extraction.py` |
| Anthropic detection, Responses-API family | `oc_extract/llm.py` | `utils/llm.py`, `llms/model_factory.py::requires_responses_api` |

Change any of these in the package. The server tests that pin them
(`test_data_extract_failure_classification`, `test_text_alignment`,
`test_etl_utils`, `test_extract_prompt_wiring`, …) run against the package's
implementation.

**Separate by design** — each side keeps its own substrate:

| Concern | Server | Package |
|---|---|---|
| Orchestration | `tasks/extract_orchestrator_tasks.py::run_extract` (Celery chord) | `oc_extract/runner.py::run_extraction` (asyncio, bounded concurrency; each document loaded once for all its columns) |
| Per-cell run | `doc_extract_query_task` | `oc_extract/engine.py::extract_column` |
| System prompt + tools | `PydanticAIDocumentAgent` (pgvector `similarity_search`, ORM readers) | `oc_extract/prompts.py::build_system_prompt` + `oc_extract/tools.py` (keyword search, hierarchy traversal, optional `semanticSearch` over an in-memory `DocumentIndex`) |
| Grounding output | creates `Annotation`s linked to `Datacell.sources` | spans + annotation ids on the record |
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

## How the server installs it

`requirements/base.txt` lists `./packages/opencontracts-extract`. pip resolves
the path against its working directory, so:

- local dev and CI install it from the repo root;
- both `compose/*/django/Dockerfile` build stages `COPY ./packages` next to
  `./requirements` before building wheels;
- the pre-commit `mypy` hook, whose isolated env lacks the package, gets its
  source from `config/settings/mypy.py` (runtime import) and
  `mypy.ini::mypy_path` (types).

Changes under `packages/` also trigger the backend workflow.
