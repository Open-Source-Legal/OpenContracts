- **The permissioning guide says in one table which function to call**
  (`docs/permissioning/consolidated_permissioning_guide.md`, "Which function do I call?"). The tables of
  `BaseService` methods, of object types and of names inside the authorization package that
  `docs/architecture/query_permission_patterns.md` had are gone. The names are in the docstring of
  `opencontractserver/shared/services/authorization/__init__.py`.
  The service catalogue there has every service. `opencontractserver/tests/architecture/test_authorization_names.py`
  compares all three with the code.
