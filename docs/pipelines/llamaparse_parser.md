# LlamaParse Parser

[LlamaParse](https://cloud.llamaindex.ai/) is LlamaIndex's hosted parsing
service. This parser sends it a PDF and turns the answer into text, structural
annotations and word positions. Documents leave your network; use the
[Docling parser](docling_parser.md) where they may not.

- Adapter: `opencontractserver/pipeline/parsers/llamaparse_parser.py::LlamaParseParser`
  reads the document from storage and holds the settings schema.
- Parser: `doc_chipper.parsers.llamaparse_parser` in [Doc Chipper](doc_chipper.md)
  calls the LlamaParse v2 API through the `llama-cloud` package
  (`requirements/ingestors/llama_cloud.txt`).

## Setup

```bash
LLAMAPARSE_API_KEY=llx-your-key   # or LLAMA_CLOUD_API_KEY
PDF_PARSER=llamaparse             # make it the default PDF parser
```

These seed the stored pipeline settings, which are what a parse uses. After
changing one on an existing install, run
`python manage.py migrate_pipeline_settings` or edit the component under System
Settings (see [Pipeline configuration](pipeline_configuration.md)).

| Setting | Variable | Default | Meaning |
|---|---|---|---|
| `api_key` | `LLAMAPARSE_API_KEY` | none | Required. Stored encrypted |
| `tier` | `LLAMAPARSE_TIER` | `cost_effective` | `fast`, `cost_effective`, `agentic` or `agentic_plus` |
| `version` | `LLAMAPARSE_VERSION` | `latest` | `latest`, or a release date to keep results reproducible |
| `language` | `LLAMAPARSE_LANGUAGE` | `en` | OCR language. Text already in the PDF does not need it |
| `result_type` | `LLAMAPARSE_RESULT_TYPE` | `json` | `json` for annotations; `markdown` or `text` for text alone |
| `extract_layout` | `LLAMAPARSE_EXTRACT_LAYOUT` | `True` | `False` also gives text alone |

Image extraction has its own settings; see the `Settings` class of the adapter.

### Cost

LlamaParse bills per page, by tier. In January 2027 that was 1 credit for
`fast`, 3 for `cost_effective`, 10 for `agentic` and 25 for `agentic_plus`
([current prices](https://developers.llamaindex.ai/llamaparse/general/pricing/)).
`cost_effective` costs what the v1 API's default mode did. The same file with
the same settings is free again within 48 hours.

`latest` changes when LlamaIndex releases a new version. For production, pin the
dated version you tested
([versions](https://developers.llamaindex.ai/llamaparse/parse/guides/tiers/)).

## What you get

| LlamaParse item | Annotation label |
|---|---|
| `heading` | Heading |
| `text`, `link` and types added later | Text Block |
| `table` | Table |
| `image` | Image |
| `list` | List |
| `header` | Page Header |
| `footer` | Page Footer |
| `code` | Code Block |

LlamaParse gives a position for each item, not for each word. Doc Chipper reads
the words from the PDF itself and links each annotation to the words inside its
box. A scanned page has no such words, so its annotations highlight as a box.

An image annotation points at the image embedded in the PDF at that place, or at
a crop of the page when there is none. There are no relationships between
annotations.

## When something goes wrong

- **A rejected request** (bad key, unknown tier or version) fails the document at
  once, with LlamaParse's reason in the error.
- **A busy or unreachable service, a failed job or an empty result** is retried by
  `ingest_doc`. The cause is in the worker log.
- **A page LlamaParse could not parse, or an item without a position,** is left
  out and the rest is kept. The worker log has a `partial` warning with the page
  number.
- **`llama-cloud is not installed`**: rebuild the image, or
  `pip install -r requirements/ingestors/llama_cloud.txt`.

## Privacy

LlamaParse keeps the upload and its result for 48 hours
([retention](https://developers.llamaindex.ai/llamaparse/general/data_retention/)).
It receives the document's contents, but not its file name or title.

## See also

- [Pipeline overview](pipeline_overview.md)
- [LlamaParse documentation](https://developers.llamaindex.ai/llamaparse/)
