# Doc Chipper (ingestion pipeline library)

[Doc Chipper](https://github.com/Open-Source-Legal/doc-chipper) is the
OpenContracts parsers, file converter, enrichers and thumbnailers as a
standalone MIT library: document bytes in, `OpenContractDocExport` out. Its
README covers the components, settings and the optional HTTP job service.

OpenContracts pins a release in `requirements/base.txt`. Every in-tree
parser, the file converter, the thumbnailers and the PDF outline enricher run
on it:

| Family | Components | Adapter base |
|---|---|---|
| Parsers | Text (with its chunkers), Markdown, Docxodus, Warp-Ingest, LlamaParse | `DocChipperParser` |
| Chunked parsers | Docling (chunk planning, reassembly, PDF splitting) | `BaseChunkedParser` |
| File converters | Gotenberg | `DocChipperAdapter` |
| Thumbnailers | PDF, text, DOCX | `DocChipperThumbnailGenerator` |
| Enrichers | PDF outline | `DocChipperAdapter` |

OpenContracts and Doc Chipper both take the export types from
[`contract-data-model`](https://github.com/Open-Source-Legal/contract-data-model)
(re-exported by `opencontractserver/types/dicts.py` and by
`doc_chipper.types.dicts`), so what Doc Chipper returns is typed as what the
server stores.
`opencontractserver/tests/test_contract_data_model.py::DocChipperSharedTypeTests`
checks that the pinned release re-exports the same objects.

## Adapters

A component that runs on Doc Chipper keeps its class path, so stored
`PipelineSettings` and `config/settings/base.py` need no change. It subclasses
`pipeline/base/doc_chipper.py::DocChipperAdapter` (parsers and thumbnailers
through the bases in the table) and names the Doc Chipper class in
`chipper_class`. A base that names none is abstract, so the registry does not
list it. The adapter keeps four things in OpenContracts:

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
- **The error type.** `doc_chipper_errors` re-raises a Doc Chipper error with
  the same message and `is_transient`: as `DocumentParsingError`, which
  `ingest_doc` retries on, or as `FileConversionError` for the converter,
  which `convert_document_to_pdf` retries on.

A parser's diagnostics, such as a page the service could not parse, are logged as
warnings (`DocChipperParser.parse_with_doc_chipper`). The export has no place for
them.

`opencontractserver/tests/test_doc_chipper_adapters.py` pins each of these for
parsers, and `test_doc_chipper_components.py` for the other families.

The other families keep what their OpenContracts base class already did:

- **Converter.** `BaseFileConverter` decides which extensions are converted
  and stores the converted PDF (`convert_document`).
- **Thumbnailers.** `BaseThumbnailGenerator.generate_thumbnail` reads the
  document's text and binary and stores the icon. Doc Chipper renders.
- **Enricher.** The adapter reads the stored PDF into memory and hands it to
  Doc Chipper; `pipeline/utils.py::run_enrichers` still isolates a failure.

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
| Which extensions are converted, storing a converted PDF | `pipeline/base/file_converter.py::BaseFileConverter` |
| Storing a thumbnail as the document icon | `pipeline/base/thumbnailer.py::BaseThumbnailGenerator` |
| Chunk fan-out across Celery tasks, scratch storage | `pipeline/base/chunked_parser.py::BaseChunkedParser`, `pipeline/chunk_artifacts.py` |
| Settings stored in the database | `documents/models.py::PipelineSettings` |
| Component registry (also embedders, rerankers, LLM and authority providers) | `pipeline/registry.py` |
| Embedders, rerankers, post-processors | `pipeline/embedders/`, `pipeline/rerankers/`, `pipeline/post_processors/` |

## How a document maps onto `DocumentInput`

`test_doc_chipper_adapters.py` pins this mapping; adapters must use the same one.

| OpenContracts | `doc_chipper.core.document.DocumentInput` | Used for |
|---|---|---|
| File bytes read from storage | `data` | The parse |
| `Document.title` | `title` | Upload filename sent to Docxodus and Warp-Ingest |
| `Document.id` | `document_id` | Docling chunk filenames, log labels |
| Resolved `PipelineSettings` | `component_settings=`, with `environ={}` | Settings; the process environment is not consulted |

## Who may import it

Only modules under `opencontractserver/pipeline/` import `doc_chipper`, plus
the listed `seam_files` of the `DOC_CHIPPER` boundary in
`opencontractserver/shared/package_boundary_audit.py`
(`tests/architecture/test_package_boundaries.py` enforces it; see
`docs/development/architecture_invariants.md`). Code that reads a parsed
document back, such as `utils/pawls_images.py`, uses the stored result and
does not need the library.

## Upgrading the pin

Change the release in `requirements/base.txt` and in the mypy hook's
`additional_dependencies` (`.pre-commit-config.yaml`) together, then run the
`test_doc_chipper_*.py` modules.
