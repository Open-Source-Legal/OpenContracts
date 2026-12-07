- `opencontractserver/shared/doc_chipper_boundary_audit.py` is now
  `opencontractserver/shared/package_boundary_audit.py`: one scanner and a
  `PackageBoundary` per split-out package (`DOC_CHIPPER`, `OC_EXTRACT`). Its
  test moved from `tests/architecture/test_doc_chipper_boundary.py` to
  `test_package_boundaries.py`. The Doc Chipper rule is unchanged.
- Ownership of the helpers the server shares with Tabula Razer is recorded in
  `docs/extract_and_retrieval/standalone_extraction.md`: one implementation in
  Tabula Razer, one re-exporting server module each.
