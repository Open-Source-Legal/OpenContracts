- **`contract_data_model` is imported only at its seam.**
  `opencontractserver/shared/package_boundary_audit.py::CONTRACT_DATA_MODEL`
  allows `opencontractserver/types/dicts.py` and
  `opencontractserver/types/enums.py`; an import anywhere else under
  `opencontractserver/`, `config/` or `scripts/` fails
  `tests/architecture/test_package_boundaries.py`. The package is in
  `FIRST_PARTY_PYTHON` (`opencontractserver/shared/first_party_pins_audit.py`),
  so it must be pinned with `==` and match the mypy hook.
- **What the server writes is checked against the shared JSON Schema.**
  `opencontractserver/tests/test_contract_data_model.py` runs the text parser,
  `build_document_export` (a PDF with token annotations, a text file with a
  span) and `build_corpus_v2_zip` (the V3 archive), and validates each result
  against the schema `contract-data-model` ships. It also pins the re-export:
  every shared type is the package's own object.
