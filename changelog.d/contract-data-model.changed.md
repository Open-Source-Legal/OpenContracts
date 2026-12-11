- **The JSON types of the data model now come from the `contract-data-model`
  package.** `opencontractserver/types/dicts.py` (55 `TypedDict`s: PAWLS,
  annotations, relationships, labels, document and corpus exports, worker
  uploads) and the `LabelType` and `ContentModality` enums in
  `opencontractserver/types/enums.py` were declared here and copied by hand
  into Doc Chipper, PlasmaPDF and Tabula Razer, where two of the copies had
  drifted. Both modules now re-export
  [`contract-data-model`](https://github.com/Open-Source-Legal/contract-data-model)
  `==0.1.0` (`requirements/base.txt`, and the mypy hook in
  `.pre-commit-config.yaml`). Every import path and type name is unchanged.
  The shapes are unchanged except that `PawlsTokenPythonType` gains the
  optional `char_start` / `char_end` Doc Chipper already writes,
  `OpenContractsLabelSetType.icon_name` may be null (as PlasmaPDF declared
  it and as analyzers send it), and bare `dict` annotations are
  `dict[str, Any]`. `PermissionTypes`, `JobStatus`,
  `ExportType`, `AnnotationFilterMode` and `types/protocols.py` stay in this
  repository. To change a shape, change it in that repository and bump the
  pin (`docs/development/dependency_pinning.md`).
- `opencontractserver/tests/test_doc_chipper_parity.py` compares the
  re-exported types with Doc Chipper's copy. It no longer filters on the
  module a type is declared in, which the re-export made false for all of
  them.
