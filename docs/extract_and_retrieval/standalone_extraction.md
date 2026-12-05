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
