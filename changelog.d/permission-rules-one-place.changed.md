- **Each access rule for annotations and labels is written once.** The READ rule for annotations
  and relationships had about seven forms, some of them in services. They now share
  `on_documents`, `rows_in_corpus` and `browse` in
  `opencontractserver/shared/services/authorization/annotations.py`, which search
  (`retrieval.py`), the label counts and the map use too. Rules for a row at hand moved to
  `annotation_rights.py`, notes and feedback to `notes.py`, the rules for using and adding
  labels to `labels.py`, and import targets to `imports.py`.
- **A lookup for a change looks among the readable rows first**
  (`authorization/lookups.py::lookup`), so that a hidden row and a missing one take the same
  query. Twenty lookups in GraphQL mutations that fetched a row with READ and then asked again
  for the change now ask once.
- **Removed:** the parameter `include_group_permissions` of `user_can` and
  `get_users_permissions_for_obj` (grants to groups always count, and nothing in the
  application switched them off), `standard.readable_tree` (it turned an unexpected error
  while a corpus list was built into a shorter list; such an error now shows),
  `opencontractserver/utils/source_visibility.py` (use `authorization/sources.py`) and
  `QuerySets._exclude_soft_deleted_doc_orphans`.
- **Models without an access rule are listed with whoever decides instead**
  (`policies.py::DECIDED_ELSEWHERE`). `tests/architecture/test_policy_register.py` fails for a
  model that is in neither list, and `test_authorization_consumers.py` now also covers rows
  that services fetch by ID or creator alone.
