- **Guards for the pinning rule** (issue #2626).
  `frontend/src/__tests__/firstPartyPins.test.ts` fails when an `@os-legal/*`
  package or `docxodus` is declared with anything but one exact version, in
  any dependency section or in `resolutions`.
  `opencontractserver/shared/first_party_pins_audit.py` fails when
  `doc-chipper`, `tabula-razer` or `plasmapdf` is not `==` pinned in
  `requirements/base.txt`, or when the mypy hook in `.pre-commit-config.yaml`
  installs a different release; it runs in
  `tests/architecture/test_first_party_pins.py` and as the `first-party-pins`
  pre-commit hook.
