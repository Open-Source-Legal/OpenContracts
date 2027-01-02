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
| `get_groups_with_perms` | `opencontractserver/shared/services/authorization/policies.py::published` | One caller. |
| Admin screens and forms | `opencontractserver/shared/admin.py` | `GuardedModelAdmin` on 27 admin classes. |
| Authentication backend, anonymous user row | `config/settings/base.py`, `opencontractserver/users/signals.py` | |

Everything else already bypassed guardian's read API. Visibility and
single-object checks are composed directly on the permission tables in
`opencontractserver/shared/services/authorization/standard.py`
(`grant_ids`, `by_own_rights`, `has_own_rights`). Guardian was a schema and a write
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
  them. The release after 4.0.0 drops the 18 that no access rule reads
  (migrations `drop_unread_grant_tables` in six apps).
- `walls.0001` creates the Walls tables. `walls.0002` copies any rows from
  guardian's two generic tables. No OpenContracts access rule reads these
  generic grants. `python manage.py remove_unread_grants` deletes the
  OpenContracts rows in the Walls copy and leaves the guardian originals intact.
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

Back up the database, stop the old release with its workers, and run migrations before
starting the new one. The old release cannot delete users or annotations once the tables
it expects are gone.

```bash
docker compose -f production.yml stop
docker compose -f production.yml --profile migrate up migrate
```

On a new database, only `walls.0001` creates tables. On an installation that
used guardian, the migrations also repair legacy grants and foreign keys.

| Migration | What it does |
| --- | --- |
| `walls.0001`, `walls.0002` (package) | Create the Walls tables and copy guardian's two generic tables into them. The originals stay. |
| `corpuses.0064_finish_guardian_upgrade` | Moves the owner grants that the old `corpuses.0028` left in the generic table to `CorpusUserObjectPermission`, where they are read. Only the current owner's grant is moved, so nobody gains access. Each one is recorded in the [audit trail](ethical_walls.md#audit-trail), without an actor. |
| (same) | Makes the foreign keys of the leftover guardian tables cascade. Django no longer knows those tables, so without this PostgreSQL refuses to delete any user, group, permission or content type that has a row in them. |

If you already use Walls, the next `migrate` runs `corpuses.0064`. It checks
both the Walls copy and the original guardian table, so it can recover owner
grants even if you already ran `remove_unread_grants`. If you also dropped the
guardian tables, grants missing from both sources cannot be recovered by the
migration.

Model-level rights on guardian's own tables (such as
`guardian.change_userobjectpermission`) are not carried over. No OpenContracts
screen asks for them.

### Rolling back

#### To 4.0.0

4.0.0 expects 18 grant tables that the next release drops, and does not know who issued an
upload token. Left like that, it cannot delete users, groups, corpuses with documents,
annotations, notes, folders or agents. Stop the application, back up the database, and run
this with the newer release's image before you deploy 4.0.0:

```bash
docker compose -f production.yml run --rm django sh -ec '
  python manage.py migrate worker_uploads 0009
  python manage.py migrate users 0036
  python manage.py migrate documents 0049
  python manage.py migrate corpuses 0066
  python manage.py migrate annotations 0112
  python manage.py migrate conversations 0020
  python manage.py migrate agents 0021
'
```

- The numbers are for the release right after 4.0.0. From a later one these commands also
  reverse whatever came on top, so read `python manage.py showmigrations` first.
- The tables come back empty. That changes nobody's access: 4.0.0 only lists such grants in
  `objectSharedWith`. Who issued an upload token is lost.
- **Do not run `migrate walls zero`.** It would delete the ethical walls that restrict
  access and their audit history. Leave `corpuses.0064` applied so deletes still work.

3.1.1 cannot run on an upgraded database, so no procedure here leads back to it. Restore the
backup instead ([release notes](../releases/v4.0.0.md#migrations-that-cannot-be-undone)),
and [empty Redis](../architecture/asynchronous-processing.md#where-queued-jobs-are-kept).

#### To a release that uses django-guardian

Only use this procedure if the target release uses guardian and the original
guardian tables are still present. **This deletes all ethical walls and the
Walls audit trail.** Guardian cannot enforce those restrictions. Stop the
application, back up the database, and ensure any required access restrictions
will still be enforced before reopening access.

First run the commands under [To 4.0.0](#to-400), because guardian releases need the same
tables. In this order only: after `walls zero` they would migrate forward again. Then run
the following command with the current Walls release's image before deploying the guardian
release.

```bash
docker compose -f production.yml run --rm django python manage.py migrate walls zero
```

This reverses `corpuses.0064`, restores guardian's foreign keys and drops the
`walls_*` tables that would otherwise block deletes in the guardian release.
Both libraries share the per-model grant tables, so grants on corpuses,
documents and other models with their own tables remain intact. A later
upgrade copies the generic tables afresh.

### Removing the guardian tables

Drop these tables only after `corpuses.0064` has run and you no longer need
to roll back to guardian.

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
| `WALLS_AUDIT_GRANTS` | `True` (env) | Record every grant and revocation in `walls.AuditEvent`. |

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

OpenContracts' own visibility queries (`standard.by_own_rights`) are unchanged.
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
