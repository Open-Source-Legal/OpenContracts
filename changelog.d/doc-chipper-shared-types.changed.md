- **Doc Chipper 0.4.0, which takes the export types from
  `contract-data-model`.** `requirements/base.txt` and the mypy hook in
  `.pre-commit-config.yaml` pin `doc-chipper==0.4.0`. Until this release Doc
  Chipper kept its own copy of the types declared for `opencontractserver/types/dicts.py`;
  it now re-exports the package this repository re-exports, so a parsed
  document it returns has the type the server stores. No shape changes and no
  behaviour changes: 0.4.0 differs from 0.3.1 only in where the types are
  declared and in requiring `contract-data-model>=0.1,<0.2`, which the
  `==0.1.0` pin here satisfies.
