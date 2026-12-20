# Standalone Extraction Package (Tabula Razer)

Tabula Razer is the fieldset extraction pipeline as a self-contained Python
package. It runs outside the Django server against an
**OpenContracts-compatible API** or a local bundle and writes
**one JSONL file per column** of the chosen fieldset, plus a `manifest.json`.

The [Tabula Razer README](https://github.com/Open-Source-Legal/tabula-razer#readme)
covers installation, CLI flags, JSONL records, and the Python API.

## Relationship to the server pipeline

Celery's `doc_extract_query_task` and the standalone runner both call
`oc_extract.engine.extract_column`. Change the system and column prompts,
tool protocol, output schema, retries, failure classification and grounding
algorithm in Tabula Razer.

| Responsibility | OpenContracts worker | Standalone runner |
|---|---|---|
| Scheduling | Celery schedules a Datacell for each document and column | The runner schedules columns with bounded concurrency |
| Document access | The cell creator must be able to read the document and its extraction corpus, and a surviving document path must link the two. A corpus-less extract runs a readable document standalone when none of its corpora is readable. A refused cell settles as `failure_mode=permission_denied` | The API or bundle supplies document text and annotations |
| Retrieval | The engine indexes visible annotations, except earlier grounding spans, with their stored positions (PDF tokens placed through the PAWLS layer), their relationships and the document's relationships (`extracts/services/cell_document.py`). It delegates semantic search to the scoped OpenContracts hybrid search service. Requests pass through the in-run history compaction (`llms/history_processors.py::CompactingModel`) | The engine builds the same index and can delegate semantic search to GraphQL |
| Model selection | The worker resolves the operator override, corpus preference, install default and provider credentials | The caller supplies the engine configuration |
| Results | The worker saves typed JSON in `Datacell.data["data"]`, links citations and saves each grounded span's PDF token or text-offset location (`utils/extraction_grounding.py`) | The runner writes the record, including evidence, to JSONL |

The engine accepts an explicit null through its typed result tool. With full
text this produces `not_found` and `failure_mode=agent_committed_none`. The
grid retains its failed-cell representation for this outcome. With only
annotation excerpts, null produces `insufficient_document_text`. The worker
can link the excerpt annotations as evidence for positive results. It only
persists new source coordinates when the index has original document text.

Short documents fit in the prompt. The worker also loads longer documents
into the per-cell index for text slices and grounding. A redelivery replaces
the previous attempt's status, log, value and sources. Identical grounded
spans reuse their annotation rows; rows nothing references any more are deleted.

## What else the server takes from it

Tabula Razer also owns a few general-purpose helpers. It needs them to run on
its own, and the server uses the same implementation so the two cannot drift.
The decision (issue #2625) is to keep one implementation there and make the
dependency explicit here:

- **One server module re-exports each helper**, and the rest of the server
  imports from that module, never from `oc_extract`.
- **Only the modules below may import `oc_extract`**
  (`opencontractserver/shared/package_boundary_audit.py::OC_EXTRACT`,
  enforced by `tests/architecture/test_package_boundaries.py`).
- **The behaviour the server depends on is pinned to the installed release**
  by `tests/test_oc_extract_contract.py`, so a pin bump that changes it fails
  in this repository and is reviewed.

| Helper | Owner | Server module | Used by | Pinned here |
|---|---|---|---|---|
| `fence_user_content`, `UNTRUSTED_CONTENT_NOTICE` | Tabula Razer (`oc_extract.prompts`) | `utils/prompt_sanitization.py` | agents, research, corpus branding, agent tasks | exact fence shape, tag escaping, the notice word for word |
| `requires_responses_api` | Tabula Razer (`oc_extract.llm`) | `llms/model_factory.py` (adds the provider check) | every agent model | the `gpt-5.6` family, delimiter-anchored; no other family |
| `is_anthropic_model` | Tabula Razer (`oc_extract.llm`) | `utils/llm.py` | the structured-response agent | provider prefix and bare `claude` names |
| `STRUCTURED_OUTPUT_RETRIES`, `TOOL_LOOP_THRESHOLD`, `EXTRACT_AGENT_REQUEST_LIMIT`, `EXTRACT_DEFAULT_TEMPERATURE`, `NONE_RESULT_*` | Tabula Razer (`oc_extract.constants`) | `constants/llm.py` | the structured-response agent | values, and the `failure_mode=` strings operators search for |
| `DEFAULT_EXTRACT_MODEL` | Tabula Razer (`oc_extract.constants`) | `constants/extraction.py` | model resolution | value |
| `parse_output_type` | Tabula Razer (`oc_extract.output_types`) | `utils/etl.py::parse_model_or_primitive` | custom extractors (`docs/walkthrough/advanced/write-your-own-extractors.md`); no server caller | `tests/test_etl_utils.py` |

The extraction seam itself is `tasks/data_extract_tasks.py`,
`extracts/services/cell_document.py` and `utils/extraction_grounding.py`.

The cost of this choice is that a change to one of these helpers needs a
Tabula Razer release even when extraction is untouched. If that starts to
happen often, or a third consumer appears, move them to a small shared package
that both depend on; the seam modules above are then the only imports to
change.

## The API contract

A source implements `oc_extract/sources/base.py::DocumentSource`:

- fieldset;
- extract target;
- documents;
- plain text;
- annotations with `parent_id` and their stored `json` position;
- *optional* PAWLS layer, annotation relationships, document relationships
  and semantic search.

The GraphQL implementation, `oc_extract/sources/graphql.py`, uses only
long-standing public fields: `fieldset.fullColumnList`, `corpus(id) { documents }`,
`document.allAnnotations(corpusId:)`, `document.txtExtractFile`,
`document.pawlsParseFile`, `document.allRelationships(corpusId:)`,
`relationship(id:)`, `document.allDocRelationships(corpusId:)`,
`extract.fullDocumentList`, `semanticSearch`.

OpenContracts' schema parity tests validate the pinned client's queries
against the served schema. Tabula Razer's integration tests execute client
queries against a checked-in SDL subset and accept a full upstream schema
through the `OC_GRAPHQL_SCHEMA` environment variable.

## How the server installs it

`requirements/base.txt` and the isolated pre-commit mypy hook pin the same
PyPI release of `tabula-razer`. The Python import is `oc_extract`. Django
image builds install its wheel with the other backend dependencies.
