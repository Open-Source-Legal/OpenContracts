- **Tabula Razer is imported only at a named seam** (issue #2625).
  `opencontractserver/shared/package_boundary_audit.py::OC_EXTRACT` lists the
  nine server modules that may import `oc_extract`, each with its reason: the
  extraction task and its two helpers, and one re-exporting module for each
  general-purpose helper the server shares with the engine. An import anywhere
  else under `opencontractserver/`, `config/` or `scripts/` fails
  `tests/architecture/test_package_boundaries.py`, as does a listed module
  that no longer imports it.
- **The shared helpers' behaviour is pinned to the installed release.**
  `tests/test_oc_extract_contract.py` holds the untrusted-content fence (exact
  shape, tag escaping) and its notice (word for word), the OpenAI
  Responses-only model family, Anthropic detection, the structured-output
  budget, the `failure_mode=` vocabulary and the default extraction model. A
  `tabula-razer` pin bump that changes any of them now fails here.
