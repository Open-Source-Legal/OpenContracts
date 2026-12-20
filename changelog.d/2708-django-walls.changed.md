- **Object permissions now run on Django Walls, a first-party replacement for django-guardian (#2708).**
  `walls/` is a standalone Django app with guardian's public API (abstract
  permission models, managers, `shortcuts`, authentication backend,
  `GuardedModelAdmin`, view mixins, decorators, template tag). It is also
  published from `Open-Source-Legal/Django-Walls`; the copy here is vendored
  until that package is released. See `docs/permissioning/django_walls.md`.
  - `config/settings/base.py`: `"guardian"` → `"walls"` in `INSTALLED_APPS`,
    `walls.backends.ObjectPermissionBackend` in `AUTHENTICATION_BACKENDS`,
    `GUARDIAN_AUTO_PREFETCH` → `WALLS_AUTO_PREFETCH`. Every `guardian` import in
    `opencontractserver/` is now a `walls` import.
  - **No schema change to the 64 per-model permission tables.** The Walls base
    classes have the same fields and constraints, so `makemigrations` reports
    nothing for them.
  - **Migration:** `walls/migrations/0001_initial.py` creates the Walls tables;
    `0002_import_guardian_permissions.py` copies any rows from
    `guardian_userobjectpermission` / `guardian_groupobjectpermission` and
    leaves those tables in place. Drop them later with
    `python manage.py walls_drop_guardian_tables --yes`.
  - `opencontractserver/corpuses/migrations/0027_*.py` and `0028_*.py` no
    longer import guardian. `0028` now writes its grant through the historical
    `CorpusUserObjectPermission` model; it used to write to guardian's generic
    table, which is never read for a model that has its own permission table.
    Databases that already applied it are unaffected.
  - `opencontractserver/utils/permissioning.py::set_permissions_for_obj_to_user`
    grants an object's whole permission set in one `INSERT`
    (`walls.shortcuts.assign_perms`); a single grant is one statement instead
    of six queries.
  - `opencontractserver/shared/architecture_audit.py::OBJECT_PERMISSION_LIBRARIES`:
    the inline-authorization audit rejects direct `walls` imports in consumer
    code, as it did for `guardian`.
  - Tooling: `walls` added to the mypy hook and CI step, the backend CI path
    filter, coverage and codecov paths, and isort's first-party list.
  - Impact: none on behaviour. The backend suite gives the same results as
    before the change.
