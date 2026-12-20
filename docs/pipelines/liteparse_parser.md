# LiteParse Parser (OCRia-nano)

`LiteParseParser` is an optional PDF parser backed by an in-repo microservice that runs
LlamaIndex's [LiteParse](https://github.com/run-llama/liteparse) (Apache-2.0) with the
[OCRia-nano](https://huggingface.co/llamaindex/OCRia-nano) OCR and layout models.

- **Text-layer pages** use the PDF's own text (PDFium); nothing is OCR'd and a page parses in
  roughly 0.1 s.
- **Scanned pages** are OCR'd with OCRia-nano (CPU only, ONNX Runtime). Each word comes back
  with its own box. LiteParse reports OCR confidence per text line; it isn't carried into
  annotations.
- LiteParse's layout blocks become structural annotations: `Section Header` (heading levels
  build the parent hierarchy, across pages), `Paragraph`, `List Item`, `Table`, `Figure`,
  `Code Block`, `Page Header`, `Page Footer`. Unknown future block kinds become `Text Block`.

## Licence — read this first

The OCRia-nano weights have a [separate model licence](https://huggingface.co/llamaindex/OCRia-nano/blob/main/LICENSE).
Review the terms for the pinned release before building, using or distributing the image.
Attachment A covers restrictions related to gross revenue, funding and competing services.
The licence defines research purposes and lists exceptions. Check that your planned use is
covered or obtain the necessary permissions from LlamaIndex.

The service is opt-in. OpenContracts leaves it out of the default stack and does not publish
an image. The local image build prints `compose/liteparse/OCRIA_NANO_LICENSE_NOTICE.txt`
and stops before downloading weights unless you set `OCRIA_NANO_ACCEPT_LICENSE=yes`.

## Enable it

```bash
# 1. Build and start the service (accepting the model licence)
OCRIA_NANO_ACCEPT_LICENSE=yes docker compose -f local.yml --profile liteparse up -d --build liteparse

# 2. Point PDFs at it: System Settings → parser for application/pdf →
#    "LiteParse Parser (OCRia-nano, REST)", or set PDF_PARSER=liteparse in the django env.
```

Use `production.yml` the same way. Django and Celery reach the service at
`http://liteparse:8000/parse` over the docker bridge (it has no host port).

## Settings

- **Parser** (`opencontractserver/pipeline/parsers/liteparse_parser.py::LiteParseParser.Settings`):
  `LITEPARSE_PARSER_SERVICE_URL`, `LITEPARSE_API_KEY`, `LITEPARSE_PARSER_TIMEOUT`,
  `LITEPARSE_USE_CLOUD_RUN_IAM_AUTH`, `LITEPARSE_MAX_FILE_SIZE_MB`. These are seeded into
  PipelineSettings by `migrate_pipeline_settings`.
- **Service** (`compose/liteparse/liteparse_service/runtime.py::load_config`):
  `LITEPARSE_API_KEY` (required), `LITEPARSE_POOL_SIZE`, `LITEPARSE_OCR_WORKERS`,
  `LITEPARSE_PARSE_TIMEOUT_SECONDS`, `LITEPARSE_MAX_PAGES`, `LITEPARSE_MAX_UPLOAD_MB`.
- **API key on both sides:** `local.yml` feeds the django/celeryworker containers and the
  service from the same host variable (default `abc123`, local use only). In production the
  service reads the host's `LITEPARSE_API_KEY`, while Django reads `.envs/.production/.django`.
  Set the same secret in both places. The production service refuses to start without a key.

## Memory and concurrency

Measured with LiteParse 2.21.3, ocria-nano 1.0.0 and scanned pages at the default 300 DPI,
one parse peaks at about **0.5 GiB + 11.5 MiB per page** (100 pages: 1.7 GiB; 300 pages:
3.8 GiB; 400 pages: 5.1 GiB). Text-layer pages cost far less. The container's `mem_limit` must
cover `LITEPARSE_POOL_SIZE` × that peak at `LITEPARSE_MAX_PAGES`. Otherwise a big scan's worker
is OOM-killed (the parse returns 503 and is retried), and with more than one worker it can take
a concurrent parse down with it.

The defaults are one worker, 300 pages and `mem_limit: 6g` (about 64% at the limit). To parse
longer scans, raise `LITEPARSE_MAX_PAGES` and `mem_limit` together, using the rule above.

- **Long text-layer PDFs:** `LITEPARSE_MAX_PAGES` counts every page, so a long text-layer PDF
  that would fit comfortably is rejected too.
- **Concurrent uploads** are limited to `LITEPARSE_POOL_SIZE`. When all workers are busy,
  the service returns a retryable 429 before buffering another PDF. The client sends one
  multipart file with a known Content-Length. Chunked uploads are rejected with 411.

The service refuses to start if the pinned model isn't installed. Without this check,
text-layer PDFs would keep parsing and scanned ones would fail later. Versions are pinned in
`compose/liteparse/requirements.txt` (LiteParse) and the Dockerfile's
`OCRIA_NANO_MODEL_VERSION`. If you bump either, re-record
`opencontractserver/tests/fixtures/liteparse/*.json`, and bump
`LITEPARSE_RESPONSE_SCHEMA_VERSION` if the response shape changed.

## How it works

The service (`compose/liteparse/liteparse_service/`) returns a fixed JSON projection of
LiteParse's result: page sizes in PDF points, text items with word boxes, and layout blocks
(`projection.py`). `liteparse_conversion.py::liteparse_response_to_export` turns that into
PAWLs tokens and annotations on the Django side, so Django never imports `liteparse`. The whole
document goes in one request, with no page-range chunking, so heading hierarchies that span
pages stay intact.

## Limits

- A page LiteParse can't extract is reported as a page error: it becomes an empty page (so
  page numbers stay aligned) and a worker warning, and the rest of the document is kept.
- A crashed or killed worker process (e.g. OOM under `mem_limit`) returns 503, so the parse is
  retried; a document LiteParse rejects (corrupt, password-protected) returns 422 and fails
  permanently.
- PDF only. Office files are converted to PDF upstream by Gotenberg when it's configured.
- Documents over `LITEPARSE_MAX_PAGES` (default 300) are rejected with a 413, after the parse.
  LiteParse would otherwise silently truncate them.
- No image tokens or multimodal image extraction yet.
- The remote-ingest worker (`scripts/remote_ingest/`) doesn't offer this parser yet.
  `LiteParseParser.parse_pdf_bytes` is the database-free entry point it would use.

End-to-end check: `docs/test_scripts/liteparse_parser_smoke_test.md`.
