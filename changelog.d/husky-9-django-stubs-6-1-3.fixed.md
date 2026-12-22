- **Git hooks install again under husky 9.** `frontend/package.json`'s `prepare`
  script used the removed `husky install <dir>` form, which husky 9 treats as
  deprecated and which ignores `<dir>`, leaving `core.hooksPath` at `.husky/_`.
  Covered by `frontend/src/__tests__/huskyPrepare.test.ts`. Run `yarn install`
  in `frontend/` to re-point an existing clone.
- **mypy under django-stubs 6.1.3.** `BaseVisibilityManager`
  (`opencontractserver/shared/Managers.py`) is now generic over its model, so
  `get_queryset` overrides may return narrower querysets. The pre-commit mypy
  hook had drifted from CI (mypy 2.0.0 and older Django pins); its `rev` and
  pins in `.pre-commit-config.yaml` now match `requirements/`.
