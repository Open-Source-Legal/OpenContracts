- `docs/permissioning/consolidated_permissioning_guide.md` states the current rules and
  nothing else (about 450 lines, was 2,832). Gone are the history, the pasted code that
  no longer existed (`PermissionAnnotatingMiddleware`, the manager overrides) and
  claims the database contradicts: an annotation never comes from both an analysis and
  an extract, and deleting either deletes the annotations it made in a corpus. It now
  also says which results are private, what still needs READ on the document itself,
  and what superusers see. The page on testing
  permissions now points to the real helpers, backend included.
  `mention_permissioning_spec.md` is one page and no longer says that a mention is plain
  text to readers without access: its text, often a title, is part of the message. A test
  (`tests/architecture/test_permission_docs.py`) fails when these docs link to a page or
  heading, or name a source file or symbol, that is gone. `CLAUDE.md`,
  `docs/development/architecture_invariants.md` and
  `docs/architecture/query_permission_patterns.md` match it.
