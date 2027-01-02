- **Each question about access has one name in the authorization package**, for many rows and for a loaded one. The table
  is in `docs/architecture/query_permission_patterns.md`. `tests/architecture/test_authorization_names.py` compares it
  with the modules about any model, and fails for a function elsewhere that only passes a question on.
  - `standard.has_own_rights` answers for the row itself, ethical walls included. `standard.can_access` was the same with them.
  - `roles.owns` is the gate for what stays with an author. `authored` was the same with a record of the refusal, and
    `attempt=False` leaves that out, as with `may`.
  - `policies.can` has `readable=True` for a row that was just found among the readable ones, as `rights` does. That was
    `can_change`.
  - `may(user, corpus, …)` names the right where `can_read_contents`, `can_change_contents` and `can_delete_contents`
    stood for it. `notes.can_access_note` is `can_read_note` and the rule `notes.CHANGES`, and
    `discussions.can_change` is the rule `discussions.CHANGES`.
- **Every policy that says who changes a row says it as a query too** (`Policy.change`). `BaseService.allowed` no
  longer loads the rows to check them one by one: 14 of 42 policies had no query.
