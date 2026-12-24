# Pinning first-party packages

OpenContracts depends on packages that were split out of it and are published
from repositories this project owns. They are 0.x-style releases, so a patch
may change a contract this repository relies on: an export shape, the DOM and
test ids the component tests target, character offsets.

**Rule: a first-party package is pinned to one exact release.** A new release
arrives as its own reviewed diff, with the test suites run against it.

## The packages

| Package | Declared in | Notes |
|---|---|---|
| `doc-chipper` | `requirements/base.txt` | Ingestion pipeline. See [Doc Chipper](../pipelines/doc_chipper.md). |
| `tabula-razer` | `requirements/base.txt` | Extraction core. See [Standalone extraction](../extract_and_retrieval/standalone_extraction.md). |
| `plasmapdf` | `requirements/base.txt` | PDF data layer. |
| `contract-data-model` | `requirements/base.txt` | The JSON types of the data model (PAWLS, annotations, exports) and their JSON Schema. Re-exported by `opencontractserver/types/`. See its [README](https://github.com/Open-Source-Legal/contract-data-model#readme). |
| `django-walls` | `requirements/base.txt` | Object permissions and ethical walls. See [Django Walls](../permissioning/django_walls.md). |
| `warp-ingest` | `requirements/lite.txt` | In-process PDF parser of the [lite profile](../configuration/lite_profile.md). |
| `@os-legal/ui` | `frontend/package.json` | Design system. |
| `@os-legal/react-contract-annotate` | `frontend/package.json` | PDF/DOCX viewer. See [Document viewer](../frontend/document_viewer.md). |
| `@os-legal/caml`, `@os-legal/caml-react` | `frontend/package.json` | Released together. `@os-legal/caml` is also in `resolutions`. |
| `docxodus` | `frontend/package.json` | DOCX WASM. |

Which modules may import `doc_chipper`, `oc_extract` and `contract_data_model`
is a separate rule:
see "A split-out package is imported only at its seam" in
[Architecture invariants](architecture_invariants.md).

## What moves together

- **A Python pin and the type-check hook.** The mypy hook in
  `.pre-commit-config.yaml` installs its own copy of `doc-chipper`,
  `tabula-razer`, `plasmapdf`, `contract-data-model` and `django-walls`
  (`additional_dependencies`). Change it in the same commit as
  `requirements/base.txt`.
- **`contract-data-model` and the packages that share its types.** Doc
  Chipper, Tabula Razer and PlasmaPDF read and write the same JSON. Within a
  release series (`0.1.x`) the package only adds types and optional keys, so a
  patch bump moves alone. A new series (`0.2`) changes a shape: bump it
  together with the releases of those packages that adopt it.
  Doc Chipper requires the series it was released against (0.4.0 requires
  `contract-data-model>=0.1,<0.2`), so pip refuses a pair of pins that
  disagree.
- **`@os-legal/caml` in `dependencies` and in `resolutions`**, together with
  `@os-legal/caml-react`. Dependabot groups the two packages
  (`.github/dependabot.yml`).
- **`warp-ingest` in `requirements/lite.txt` and the Warp-Ingest image** in
  `compose/compose.images.yml`. The in-process parser and the sidecar are the
  same engine and must produce the same output for the same PDF
  (`test_lite_components.py::WarpIngestPinTests`).
- **`docxodus` and the Docxodus parser image** in `compose/compose.images.yml`.
  The browser and the parser must agree on character offsets, so Dependabot
  ignores `docxodus` and the pair is bumped by hand.

## Enforcement

| Side | Check | Runs in |
|---|---|---|
| Python pins, hook in step with them | `opencontractserver/shared/first_party_pins_audit.py`, tested by `opencontractserver/tests/architecture/test_first_party_pins.py` | Backend CI, and the `first-party-pins` pre-commit hook |
| npm pins, including `resolutions` | `frontend/src/__tests__/firstPartyPins.test.ts` | Frontend CI (`yarn test:unit`) |

Each check names the offending entry and the fix. The npm check covers every
`@os-legal/*` package, so a new one is covered without a change here.

## Adding a first-party package

- Python: add it to `FIRST_PARTY_PYTHON` in `first_party_pins_audit.py` and
  pin it with `==` in `requirements/base.txt`.
- npm outside the `@os-legal` scope: add it to `FIRST_PARTY_PACKAGES` in
  `firstPartyPins.test.ts`.
- Add a row to the table above.
