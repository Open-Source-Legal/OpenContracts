- **The owner grants that the django-guardian upgrade restores are in the audit
  trail.** `opencontractserver/corpuses/migrations/0064_finish_guardian_upgrade.py`
  gives owners of older corpuses their `permission_corpus` grant, but wrote no
  `walls.AuditEvent`, although `docs/permissioning/ethical_walls.md` promises one
  for every grant. It now records each grant it adds, without an actor, unless
  `WALLS_AUDIT_GRANTS=false`. Grants that an owner already had are not recorded.
  - An install that ran `corpuses.0064` before this change keeps its grants
    without entries. No release contained that version.
  - Tests: `opencontractserver/tests/permissioning/test_guardian_upgrade.py`.
    The manual script `docs/test_scripts/guardian-to-walls-upgrade.md` now shows
    the entry, and its second step enters the right directory.
