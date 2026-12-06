- **Architecture invariant: Doc Chipper is imported only behind the pipeline
  adapters.** `opencontractserver/shared/doc_chipper_boundary_audit.py` scans
  `opencontractserver/`, `config/` and `scripts/` (tests excluded) and allows
  `import doc_chipper` only under `opencontractserver/pipeline/` and in its
  `ALLOWED_FILES` (today `scripts/remote_ingest/parsers.py`). Enforced by
  `tests/architecture/test_doc_chipper_boundary.py`; documented in
  `docs/development/architecture_invariants.md`.
