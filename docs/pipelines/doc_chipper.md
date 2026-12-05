# Doc Chipper (ingestion pipeline library)

[Doc Chipper](https://github.com/Open-Source-Legal/doc-chipper) is the
OpenContracts parsers, file converter, enrichers and thumbnailers as a
standalone MIT library: document bytes in, `OpenContractDocExport` out. Its
README covers the components, settings and the optional HTTP job service.

OpenContracts pins a release in `requirements/base.txt` and is moving its
in-tree components onto it, one family at a time.

## Status

The in-tree components in `opencontractserver/pipeline/` still run ingestion.
`opencontractserver/tests/test_doc_chipper_parity.py` runs each in-tree
component and its Doc Chipper counterpart on the same input and the same
stubbed service response, and compares the request sent and the result
returned. A case is deleted together with the in-tree code it compares.

## What stays in OpenContracts

| Responsibility | Where |
|---|---|
| Persisting an export (labels, annotations, relationships, PAWLs) | `pipeline/base/parser.py::BaseParser.save_parsed_data` |
| Celery orchestration, retries, document status | `tasks/doc_tasks.py::ingest_doc`, `tasks/chunk_tasks.py` |
| Settings stored in the database | `documents/models.py::PipelineSettings` |
| Component registry (also embedders, rerankers, LLM and authority providers) | `pipeline/registry.py` |
| Embedders, rerankers, post-processors | `pipeline/embedders/`, `pipeline/rerankers/`, `pipeline/post_processors/` |

## How a document maps onto `DocumentInput`

The parity test pins this mapping; adapters must use the same one.

| OpenContracts | `doc_chipper.core.document.DocumentInput` | Used for |
|---|---|---|
| File bytes read from storage | `data` | The parse |
| `Document.title` | `title` | Upload filename sent to Docxodus and Warp-Ingest |
| `Document.id` | `document_id` | Docling chunk filenames, log labels |
| Resolved `PipelineSettings` | `component_settings=`, with `environ={}` | Settings; the process environment is not consulted |

## Upgrading the pin

Change the release in `requirements/base.txt` and in the mypy hook's
`additional_dependencies` (`.pre-commit-config.yaml`) together, then run the
parity test.
