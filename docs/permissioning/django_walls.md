# Django Walls: the object-permission library

OpenContracts stores and checks object permissions with **Django Walls**
(`django-walls` on PyPI, import name `walls`), a first-party, drop-in
replacement for django-guardian. This page records why it replaced guardian,
what the replacement covers, and what an operator has to do. The package's own
documentation is its [README](https://github.com/Open-Source-Legal/Django-Walls#readme).

Walls is a standalone Django app, developed in
[Open-Source-Legal/Django-Walls](https://github.com/Open-Source-Legal/Django-Walls)
and pinned to an exact release in `requirements/base.txt` like the other
first-party packages (`docs/development/dependency_pinning.md`).

## How OpenContracts used django-guardian

An audit of the codebase before the switch found a narrow surface:

| Use | Where | Notes |
| --- | --- | --- |
| Abstract bases for per-model permission tables | 32 models, 64 `*UserObjectPermission` / `*GroupObjectPermission` classes across `opencontractserver/*/models.py` | "Direct foreign key" mode. These tables hold essentially all grants. |
| `assign_perm` / `remove_perm` | `opencontractserver/utils/permissioning.py::set_permissions_for_obj_to_user`, tests, two old corpus migrations | The only production write path. |
| `get_objects_for_user` | `opencontractserver/shared/services/authorization/mentions.py` | One caller. |
| `get_groups_with_perms` | `opencontractserver/shared/services/authorization/standard.py::is_published` | One caller. |
| Admin screens and forms | `opencontractserver/shared/admin.py` | `GuardedModelAdmin` on 27 admin classes. |
| Authentication backend, anonymous user row | `config/settings/base.py`, `opencontractserver/users/signals.py` | |

Everything else already bypassed guardian's read API. Visibility and
single-object checks are composed directly on the permission tables in
`opencontractserver/shared/services/authorization/standard.py`
(`grant_ids`, `authorized`, `can_access`). Guardian was a schema and a write
helper more than a permission engine.

Three things made it worth replacing:

1. **Write cost.** Each `assign_perm` was six queries (permission lookup, its
   content type, `SELECT`, savepoint, `INSERT`, release). Granting the seven
   permissions of a new object took 42.
2. **`GUARDIAN_AUTO_PREFETCH = True`** loaded a user's grants from *every*
   permission table (64 here) on the first `user.has_perm(perm, obj)`.
3. **No way to take access away.** Guardian only grants. Legal work needs
   ethical walls that override grants; see
   [`ethical_walls.md`](ethical_walls.md).

## What changed

- `guardian` is replaced by `walls` in `INSTALLED_APPS`,
  `AUTHENTICATION_BACKENDS` and every import. `requirements/base.txt` pins
  `django-walls` in place of django-guardian.
- The 64 permission tables are untouched. The Walls base classes have the same
  fields and constraints as guardian's, so `makemigrations` reports nothing for
  them.
- `walls.0001` creates the Walls tables. `walls.0002` copies any rows from
  guardian's two generic tables. (Only models without their own permission
  table use those. The original `corpuses.0028` also wrote to them by mistake.)
- `corpuses.0027` and `corpuses.0028` no longer import guardian. `0028` now
  writes its grant through the historical `CorpusUserObjectPermission` model.
  It previously wrote to guardian's generic table, which is never read for a
  model that has its own table. Databases that already applied it are repaired
  by `corpuses.0064`.
- `corpuses.0064` finishes the upgrade on a database that used guardian. See
  [below](#upgrading-an-existing-install).
- `opencontractserver/shared/architecture_audit.py::OBJECT_PERMISSION_LIBRARIES`
  makes the inline-authorization audit reject direct `walls` imports in
  consumer code, as it did for `guardian`.
- `set_permissions_for_obj_to_user` grants an object's whole permission set in
  one `INSERT` (`walls.shortcuts.assign_perms`). The per-permission revocation
  sweep that precedes it on a replacement is unchanged, because existing tests
  pin that each permission is revoked through `remove_perm`; batching it with
  `walls.shortcuts.set_perms` is a possible follow-up.
- Ethical walls are available, off by default. See
  [`ethical_walls.md`](ethical_walls.md).

## Upgrading an existing install

Back up the database, then deploy as usual, migrations first:

```bash
docker compose -f production.yml --profile migrate up migrate
```

No other step is needed, whichever release you come from. These migrations do
the work. On a database that never had guardian, only `walls.0001` does
anything:

| Migration | What it does |
| --- | --- |
| `walls.0001`, `walls.0002` (package) | Create the Walls tables and copy guardian's two generic tables into them. The originals stay. |
| `corpuses.0064_finish_guardian_upgrade` | Moves the owner grants that the old `corpuses.0028` left in the generic table to `CorpusUserObjectPermission`, where they are read. Only the current owner's grant is moved, so nobody gains access. |
| (same) | Makes the foreign keys of the leftover guardian tables cascade. Django no longer knows those tables, so without this PostgreSQL refuses to delete any user, group, permission or content type that has a row in them. |

An install that already moved to Walls without `corpuses.0064` gets the same
repair from its next `migrate`.

Model-level rights on guardian's own tables (such as
`guardian.change_userobjectpermission`) are not carried over. No OpenContracts
screen asks for them.

### Rolling back

Stop the application, undo the Walls migrations with the new release's image, and
only then deploy the previous release:

```bash
docker compose -f production.yml run --rm django python manage.py migrate walls zero
```

This also reverses `corpuses.0064` and puts guardian's foreign keys back. Do not
skip it: the old release does not know the `walls_*` tables, so they would block
its deletes in the same way. It deletes any ethical walls and the audit trail.
Grants on corpuses, documents and every other model with its own table are shared
by both libraries and are not affected. A later upgrade copies the generic
tables afresh.

### Removing the guardian tables

Once you no longer need to roll back:

```bash
docker compose -f production.yml run --rm django python manage.py walls_drop_guardian_tables         # report only
docker compose -f production.yml run --rm django python manage.py walls_drop_guardian_tables --yes   # drop
```

## Settings

| Setting | OpenContracts default | Purpose |
| --- | --- | --- |
| `WALLS_AUTO_PREFETCH` | `True` | Replaces `GUARDIAN_AUTO_PREFETCH`. Loads grants one model at a time. |
| `ANONYMOUS_USER_NAME` | `"Anonymous"` | Unchanged. |
| `WALLS_ENFORCE_WALLS` | `False` (env) | Ethical walls. See [`ethical_walls.md`](ethical_walls.md). |
| `WALLS_SUPERUSER_BYPASSES_WALLS` | `False` (env) | Whether walls bind superusers. |
| `WALLS_AUDIT_GRANTS` | `False` (env) | Record every grant and revocation in `walls.AuditEvent`. |

## Performance

Measured against django-guardian 3.5.3 on PostgreSQL 16, 200,000 rows per
model. The full table and method are in the package's
[benchmarks](https://github.com/Open-Source-Legal/Django-Walls/tree/main/benchmarks).

| Operation | Before | After |
| --- | --- | --- |
| One grant | 6 queries | 1 |
| Seven permissions on a new object | 42 queries | 1 |
| Objects a user may read (one permission, user and group grants) | 20.8 ms | 3.6 ms |
| Users and groups holding permissions on an object | 106 queries | 5 |

OpenContracts' own visibility queries (`standard.authorized`) are unchanged.
They still combine the public flag, authorship and the two grant tables with
`OR`, which makes PostgreSQL test every row of the table. Rewriting that
predicate as one `IN (... UNION ALL ...)`, as Walls now does internally, is a
separate change worth measuring on production-sized data.

## Verification

- The package's own suite runs in its repository's CI, on SQLite and
  PostgreSQL across Django 5.0 to 6.1, and against the built wheel.
- django-guardian's own test-suite was run against Walls: 482 of 505 pass
  unchanged; the rest assert guardian internals or the deliberate differences
  listed in the package [README](https://github.com/Open-Source-Legal/Django-Walls#readme).
- The backend suite gives the same results as on `main`.
- The upgrade is covered by
  `opencontractserver/tests/permissioning/test_guardian_upgrade.py`, and by hand
  from a real guardian release in
  [`guardian-to-walls-upgrade.md`](../test_scripts/guardian-to-walls-upgrade.md).
