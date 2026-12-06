# Doc Chipper (ingestion pipeline library)

[Doc Chipper](https://github.com/Open-Source-Legal/doc-chipper) is the
OpenContracts parsers, file converter, enrichers and thumbnailers as a
standalone MIT library: document bytes in, `OpenContractDocExport` out. Its
README covers the components, settings and the optional HTTP job service.

OpenContracts pins a release in `requirements/base.txt` and is moving its
in-tree components onto it, one family at a time.

## Status

| Component | Runs on |
|---|---|
| Text parser, text chunkers, Markdown parser | Doc Chipper |
| Docxodus, Warp-Ingest and LlamaParse parsers | Doc Chipper |
| Docling parser, chunk planning and reassembly, PDF splitting | Doc Chipper |
| Gotenberg converter, PDF outline enricher, thumbnailers | In-tree |

For the components still in-tree,
`opencontractserver/tests/test_doc_chipper_parity.py` runs each one and its
Doc Chipper counterpart on the same input and the same stubbed service
response, and compares the request sent and the result returned. A case is
deleted together with the in-tree code it compares.

## Adapters

A component that runs on Doc Chipper keeps its class path, so stored
`PipelineSettings` and `config/settings/base.py` need no change. It subclasses
`pipeline/base/doc_chipper.py::DocChipperParser` and names the Doc Chipper
class in `chipper_class`. The adapter keeps four things in OpenContracts:

- **The settings schema.** The component's `Settings` dataclass is what an
  administrator edits. Its resolved values are passed to Doc Chipper
  explicitly, with an empty environment.
- **Settings precedence.** `BaseParser.parse_document` lets stored settings win
  over call kwargs (issue #2115). Doc Chipper receives the merged result.
- **Reading the document** from storage. A parser with a database-free bytes
  entry point (`parse_docx_bytes`, `parse_pdf_bytes`, which the remote ingest
  worker also calls) goes through `parse_bytes_with_doc_chipper`; the others
  use `document_input`. Storage-level guards stay here too, such as
  Warp-Ingest's size check before the file is read.
- **The error type.** `doc_chipper_errors` re-raises a Doc Chipper error as
  `DocumentParsingError` with the same message and `is_transient`, which is
  what `ingest_doc` retries on.

`opencontractserver/tests/test_doc_chipper_adapters.py` pins each of these.

## Storage and limits

`pipeline/base/doc_chipper.py::configure_doc_chipper` runs once at startup
(`documents/apps.py::DocumentsConfig.ready`). It gives Doc Chipper two things
it would otherwise take from its own defaults:

- **Image storage.** `StorageImageStore` writes extracted images to Django's
  default storage under `documents/<id>/images/`, and PAWLs image tokens carry
  the stored path. Without it Doc Chipper inlines each image as base64.
- **Image limits.** `MAX_IMAGE_SIZE_BYTES`, `MAX_TOTAL_IMAGES_SIZE_BYTES` and
  `IMAGE_EXTRACTION_GC_INTERVAL_PAGES` from Django settings. Doc Chipper's
  `DOC_CHIPPER_*` environment variables are not used.

The extraction DPI is a per-parser setting (`image_dpi`), passed with the
other settings.

## What stays in OpenContracts

| Responsibility | Where |
|---|---|
| Persisting an export (labels, annotations, relationships, PAWLs) | `pipeline/base/parser.py::BaseParser.save_parsed_data` |
| Celery orchestration, retries, document status | `tasks/doc_tasks.py::ingest_doc`, `tasks/chunk_tasks.py` |
| Chunk fan-out across Celery tasks, scratch storage | `pipeline/base/chunked_parser.py::BaseChunkedParser`, `pipeline/chunk_artifacts.py` |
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
