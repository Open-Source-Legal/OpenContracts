- **Removed the `django-guardian` dependency (#2708)** from
  `requirements/base.txt` and the mypy hook's `additional_dependencies` in
  `.pre-commit-config.yaml`. Its role is filled by the first-party
  `django-walls` package.
