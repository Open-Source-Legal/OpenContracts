# Django Walls: the object-permission library

OpenContracts stores and checks object permissions with **Django Walls**
(`walls/`), a first-party, drop-in replacement for django-guardian. This page
records why it replaced guardian, what the replacement covers, and what an
operator has to do. The package's own documentation is `walls/README.md`.

Walls is a standalone Django app with no imports from `opencontractserver` or
`config`. It is developed in
[Open-Source-Legal/Django-Walls](https://github.com/Open-Source-Legal/Django-Walls);
the copy in `walls/` is vendored until the package is published, after which
it becomes a pinned dependency like the other first-party packages
(`docs/development/dependency_pinning.md`).

## How OpenContracts used django-guardian

An audit of the codebase before the switch found a narrow surface:

| Use | Where | Notes |
| --- | --- | --- |
| Abstract bases for per-model permission tables | 32 models, 64 `*UserObjectPermission` / `*GroupObjectPermission` classes across `opencontractserver/*/models.py` | "Direct foreign key" mode. These tables hold essentially all grants. |
| `assign_perm` / `remove_perm` | `opencontractserver/utils/permissioning.py::set_permissions_for_obj_to_user`, tests, two old corpus migrations | The only production write path. |
| `get_objects_for_user` | `opencontractserver/shared/services/authorization/mentions.py` | One caller. |
| `get_groups_with_perms` | `opencontractserver/shared/services/authorization/standard.py::is_published` | One caller. |
| Admin screens and forms | `opencontractserver/shared/admin.py` | `GuardedModelAdmin` on 39 admin classes. |
| Authentication backend, anonymous user row | `config/settings/base.py`, `opencontractserver/users/signals.py` | |

Everything else already bypassed guardian's read API. Visibility and
single-object checks are composed directly on the permission tables in
`opencontractserver/shared/services/authorization/standard.py`
(`grant_ids`, `authorized`, `can_access`). Guardian was a schema and a write
helper more than a permission engine.

Three things made it worth replacing:

1. **Write cost.** Each `assign_perm` was five round trips (permission lookup,
   `SELECT`, savepoint, `INSERT`, release). Replacing a user's permissions on
   one object cost about 45.
2. **`GUARDIAN_AUTO_PREFETCH = True`** loaded a user's grants from *every*
   permission table (64 here) on the first `user.has_perm(perm, obj)`.
3. **No way to take access away.** Guardian only grants. Legal work needs
   ethical walls that override grants; see
   [`ethical_walls.md`](ethical_walls.md).

## What changed

- `guardian` is replaced by `walls` in `INSTALLED_APPS`,
  `AUTHENTICATION_BACKENDS` and every import. django-guardian is no longer in
  `requirements/base.txt`.
- The 64 permission tables are untouched. The Walls base classes have the same
  fields and constraints as guardian's, so `makemigrations` reports nothing for
  them.
- `walls.0001` creates the Walls tables. `walls.0002` copies any rows from
  guardian's two generic tables. (Only models without their own permission
  table use those; in OpenContracts that is a handful of legacy rows.)
- `corpuses.0027` and `corpuses.0028` no longer import guardian. `0028` now
  writes its grant through the historical `CorpusUserObjectPermission` model.
  It previously wrote to guardian's generic table, which is never read for a
  model that has its own table. Databases that already applied it are
  unaffected.
- `opencontractserver/shared/architecture_audit.py::OBJECT_PERMISSION_LIBRARIES`
  makes the inline-authorization audit reject direct `walls` imports in
  consumer code, as it did for `guardian`.
- `set_permissions_for_obj_to_user` replaces a user's permissions on an object
  in two statements instead of about 45.

## Deploying

No manual steps beyond the normal migrate-first deployment:

```bash
docker compose -f production.yml --profile migrate up migrate
```

After the release is stable, the old guardian tables can be dropped:

```bash
docker compose -f production.yml run --rm django python manage.py walls_drop_guardian_tables         # report only
docker compose -f production.yml run --rm django python manage.py walls_drop_guardian_tables --yes   # drop
```

To roll back, redeploy the previous release. The guardian tables are still
there until the command above is run, and the per-model permission tables are
shared by both libraries.

## Settings

| Setting | OpenContracts default | Purpose |
| --- | --- | --- |
| `WALLS_AUTO_PREFETCH` | `True` | Replaces `GUARDIAN_AUTO_PREFETCH`. Loads grants one model at a time. |
| `ANONYMOUS_USER_NAME` | `"Anonymous"` | Unchanged. |
| `WALLS_ENFORCE_WALLS` | `False` (env) | Ethical walls. See [`ethical_walls.md`](ethical_walls.md). |
| `WALLS_SUPERUSER_BYPASSES_WALLS` | `False` (env) | Whether walls bind superusers. |
| `WALLS_AUDIT_GRANTS` | `False` (env) | Record every grant and revocation in `walls.AuditEvent`. |

## Verification

- The package's own suite (`walls/tests`, 149 tests) runs with the backend
  suite, and standalone on SQLite and PostgreSQL.
- django-guardian's own test-suite was run against Walls: 482 of 505 pass
  unchanged; the rest assert guardian internals or the deliberate differences
  listed in `walls/README.md`.
- The backend suite passes with the same results as on `main`.
