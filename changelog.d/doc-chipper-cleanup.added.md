- **Architecture invariant: Doc Chipper is imported only behind the pipeline
  adapters.** `opencontractserver/shared/package_boundary_audit.py` scans
  `opencontractserver/`, `config/` and `scripts/` (tests excluded) and allows
  `import doc_chipper` only under `opencontractserver/pipeline/` and in its
  listed seam files (today `scripts/remote_ingest/parsers.py`). Enforced by
  `tests/architecture/test_package_boundaries.py`; documented in
  `docs/development/architecture_invariants.md`.
