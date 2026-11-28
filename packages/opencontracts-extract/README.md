# opencontracts-extract

OpenContracts' structured data extraction pipeline as a standalone Python
package. Point it at any **OpenContracts-compatible API**, pick a fieldset, and
it writes **one JSONL file per field**. Each file has one line per document.

```
out/
├── effective-date.jsonl      ← column "Effective Date"
├── governing-law.jsonl       ← column "Governing Law"
├── parties.jsonl             ← column "Parties"
└── manifest.json             ← run metadata: fieldset, model, counts, skipped columns
```

The OpenContracts server imports its extraction core from this package
(`docs/extract_and_retrieval/standalone_extraction.md`). A standalone run
therefore follows the same protocol as the server's `doc_extract_query_task`:

- the same prompt assembly (query or `match_text`, `|||` few-shot examples, and
  fenced, injection-safe `instructions` / `must_contain_text` / `limit_to_label`);
- full-text injection for short documents;
- the same temperature rule (0 for Claude models) and request budget;
- the same `failure_mode` vocabulary.

The difference is where it reads from. A pydantic-ai agent works against an
in-memory index of the document's **annotations, structural and
non-structural, and the hierarchy that links them**. It can search them,
walk sections up and down, and read whole subtrees.

## Install

```bash
pip install "opencontracts-extract[openai]"      # or [anthropic], [google], [all]
# from a checkout of the OpenContracts repo:
pip install -e "packages/opencontracts-extract[all,test]"
```

Python 3.10+, Linux / macOS / Windows. Provider keys come from the usual
environment variables (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ...).

## Command line

```bash
export OC_API_TOKEN=...     # a JWT, an API key (--auth-scheme KEY) or an automation credential

# every document in a corpus
oc-extract run --api-url https://contracts.example.com \
  --fieldset 12 --corpus 4 --output-dir out/ --model openai:gpt-4o-mini

# specific documents (add --corpus to include that corpus's non-structural annotations)
oc-extract run --api-url ... --fieldset 12 --document 101 --document 102 --output-dir out/

# the documents of an existing server extract (its fieldset is used unless --fieldset is given)
oc-extract run --api-url ... --extract 31 --output-dir out/

# see what a fieldset will do before spending tokens
oc-extract fieldset --api-url ... --fieldset 12
```

`run` prints the JSONL paths (one per extracted column) to stdout. Progress
and a summary go to stderr. IDs can be Relay global IDs or numeric primary
keys.

| Flag | Default | Meaning |
|---|---|---|
| `--model` | `openai:gpt-4o-mini` | Any pydantic-ai model spec. `test` makes no LLM calls (plumbing check). `openai:gpt-5.6*` is routed to the Responses API automatically. |
| `--concurrency` | 4 | Concurrent cells, and documents held in memory. |
| `--request-limit` | 20 | Model requests allowed per cell. |
| `--full-text-char-limit` | 24000 | Documents this short are inlined into the prompt. |
| `--no-semantic-search` | off | Drop the server-side `semanticSearch` tool; keyword search over annotations is always available. |
| `--no-grounding` | off | Skip locating extracted strings in the text. |
| `--include-llm-log` | off | Store each cell's full message history. |
| `--resume` | off | Keep `completed` / `not_found` lines in `--output-dir` and run the rest. |
| `--strict` | off | Exit 3 if any cell failed. |

Offline runs read a JSON bundle (format: `oc_extract/sources/bundle.py`)
instead of an API:

```bash
oc-extract run --bundle bundle.json --fieldset fs-1 --corpus c-1 --output-dir out/
```

## Output record

Each line of `<column>.jsonl` is one `ExtractionRecord` (`oc_extract/models.py`):

```json
{"schema_version": 1, "fieldset_id": "RmllbGRzZXRUeXBlOjEy", "column_id": "...",
 "column_name": "Governing Law", "document_id": "...", "document_title": "Mutual NDA",
 "status": "completed", "data": "the State of Delaware", "output_type": "str",
 "extract_is_list": false,
 "sources": ["QW5ub3RhdGlvblR5cGU6OTE="],
 "grounding": [{"query_text": "the State of Delaware", "matched_text": "the State of Delaware",
                "char_start": 1840, "char_end": 1861, "match_type": "exact", "match_quality": 1.0,
                "annotation_ids": ["QW5ub3RhdGlvblR5cGU6OTE="]}],
 "failure_mode": null, "error": null, "model": "openai:gpt-4o-mini",
 "usage": {"requests": 3, "input_tokens": 5120, "output_tokens": 64},
 "started_at": "...", "completed_at": "..."}
```

- **`status`**: one of
  - `completed`: a value was extracted;
  - `not_found`: the agent explicitly committed to "not in this document" (`failure_mode: agent_committed_none`);
  - `failed`: no answer. `failure_mode` says why:
    - from the server's vocabulary: `usage_limit_exceeded`, `tool_loop_no_output`, `no_final_response`;
    - added by this package: `invalid_output`, `invalid_column`, `document_load_failed`, `exception`.
- **`sources`**: annotation IDs the agent's tools surfaced while answering. These are the citations, the same signal as the server's `Datacell.sources`.
- **`grounding`**: where each extracted string sits in the document text, plus the most specific annotations containing it.

Columns this package cannot run are listed under `skipped_columns` in the
manifest:

- manual-entry metadata columns;
- columns with a custom server-side `task_name`;
- columns with no `query` / `match_text`.

## What "OpenContracts-compatible" means

A source implements `oc_extract.sources.DocumentSource`:

| Method | OpenContracts GraphQL field used |
|---|---|
| `get_fieldset` | `fieldset(id) { fullColumnList }` |
| `get_extract` | `extract(id) { fieldset corpus fullDocumentList }` |
| `list_documents` | `documents(inCorpusWithId:)` (paginated) / `document(id)` (alias-batched) |
| `get_document_text` | `document { txtExtractFile }` (fetched; auth only sent to the API's own origin) |
| `get_annotations` | `document { allAnnotations(corpusId:) { … parent { id } annotationLabel { … } } }` |
| `semantic_search` *(optional)* | `semanticSearch(documentId:, corpusId:)` |

`OpenContractsGraphQLSource` talks to an OpenContracts server. `BundleSource`
reads a static JSON file. Anything else (another document store, an export)
only has to implement those methods. When a source has no plain-text extract,
the index rebuilds the text from the structural annotations.

## Python API

```python
from oc_extract import DocumentSelection, EngineConfig, OpenContractsGraphQLSource, run_extraction

async with OpenContractsGraphQLSource("https://contracts.example.com", token=token) as source:
    result = await run_extraction(
        source,
        fieldset_id="12",
        selection=DocumentSelection(corpus_id="4"),
        output_dir="out",
        config=EngineConfig(model="anthropic:claude-sonnet-5-5"),
    )
result.files          # [Path("out/effective-date.jsonl"), ...]
```

`extract_column(DocumentContext, Column, ...)` runs a single cell when you
need finer control.

## Agent tools

| Tool | Purpose |
|---|---|
| `similarity_search` | Server-side vector search (when the source supports it) |
| `search_annotations` | IDF-weighted keyword search; filter by structural / label |
| `get_document_outline` | Section tree of structural annotations |
| `get_annotation` | One annotation with its ancestors and children |
| `get_subtree_text` | A section's full text from its heading |
| `list_annotation_labels` | Labels present, with counts |
| `load_document_text` | Raw text slices |

## Development

```bash
pip install -e "packages/opencontracts-extract[test]"
pytest packages/opencontracts-extract
```

The tests make no network or LLM calls:

- the GraphQL client runs against an in-process fake OpenContracts server (`httpx.MockTransport`);
- the agent runs on pydantic-ai's `FunctionModel` / `TestModel`.
