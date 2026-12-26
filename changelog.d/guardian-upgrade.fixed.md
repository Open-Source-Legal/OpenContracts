- **Existing installs can delete users and groups again after the move from
  django-guardian to Django Walls.** Guardian's two generic tables stay in the
  database after the upgrade, and their foreign keys made PostgreSQL refuse to
  delete any user, group, permission or content type with a row in them
  (`IntegrityError … guardian_userobjectpermission_user_id_…_fk_users_user_id`).
  The original `corpuses.0028` had written such a row for every corpus owner of
  the time.
  - New migration `opencontractserver/corpuses/migrations/0064_finish_guardian_upgrade.py`
    makes those foreign keys cascade. It also moves the owner grants that
    `corpuses.0028` left in the generic table to `CorpusUserObjectPermission`, so
    owners of older corpuses see `permission_corpus` in `myPermissions`. Only
    the current owner's grant moves. If `remove_unread_grants` already removed
    the Walls copy, the migration can recover it from the original guardian table.
  - The normal `migrate` runs the repair on the selected database, including
    installs that already use Walls. Updating guardian's foreign keys briefly
    locks the users table.
  - Keep the Walls tables when rolling back to an earlier Walls release.
    **Only for a rollback to guardian**, `python manage.py migrate walls zero`
    restores guardian's foreign keys and deletes all ethical walls and the
    Walls audit trail. See `docs/permissioning/django_walls.md` before proceeding.
  - Tests: `opencontractserver/tests/permissioning/test_guardian_upgrade.py`;
    manual run from a real guardian release in
    `docs/test_scripts/guardian-to-walls-upgrade.md`.
