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
    the current owner's grant moves; nobody gains access.
  - Migration notes: runs with the normal `migrate`, also on installs that
    already use Walls. It does nothing without guardian tables. It briefly
    locks the users table.
  - Rolling back to a guardian release now starts with
    `python manage.py migrate walls zero`, which restores guardian's foreign
    keys. Without it the `walls_*` tables block the old release's deletes in the
    same way. See `docs/permissioning/django_walls.md`.
  - Tests: `opencontractserver/tests/permissioning/test_guardian_upgrade.py`;
    manual run from a real guardian release in
    `docs/test_scripts/guardian-to-walls-upgrade.md`.
