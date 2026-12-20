# Django Walls

Object-level permissions for Django, with ethical walls.

Django Walls is a drop-in replacement for
[django-guardian](https://github.com/django-guardian/django-guardian). It keeps
guardian's models, managers, shortcuts, authentication backend, admin, mixins
and decorators under the same names, runs the common paths in fewer queries,
and adds what legal and other professional-services software needs on top:

- **Ethical walls** (information barriers). A wall takes access away and
  overrides every grant, however it was made.
- **An audit trail** of who changed access, when, and for whom.

Requires Django 5.0 or newer and Python 3.10 or newer. Tested on Django 5.0,
5.1, 5.2, 6.0 and 6.1, on PostgreSQL and SQLite.

## Contents

- [Install](#install)
- [Migrating from django-guardian](#migrating-from-django-guardian)
- [Granting and checking permissions](#granting-and-checking-permissions)
- [Ethical walls](#ethical-walls)
- [Audit trail](#audit-trail)
- [Performance](#performance)
- [Settings](#settings)
- [Differences from django-guardian](#differences-from-django-guardian)
- [Running the tests](#running-the-tests)

## Install

```python
INSTALLED_APPS = [
    # ...
    "walls",
]

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "walls.backends.ObjectPermissionBackend",
]
```

```bash
python manage.py migrate walls
```

## Migrating from django-guardian

1. Replace `"guardian"` with `"walls"` in `INSTALLED_APPS` and
   `guardian.backends.ObjectPermissionBackend` with
   `walls.backends.ObjectPermissionBackend` in `AUTHENTICATION_BACKENDS`.
2. Change imports from `guardian.` to `walls.`. Module and object names are the
   same (`walls.shortcuts.assign_perm`, `walls.models.UserObjectPermissionBase`,
   `walls.admin.GuardedModelAdmin`, and so on).
3. Run `python manage.py migrate`.
4. Uninstall django-guardian.

What happens to your data:

| Where the grants live | What the migration does |
| --- | --- |
| **Direct tables** - your own `class XUserObjectPermission(UserObjectPermissionBase)` models | Nothing. The base classes have the same fields and constraints, so `makemigrations` reports no changes and the tables are used as they are. |
| **Generic tables** - `guardian_userobjectpermission`, `guardian_groupobjectpermission` | `walls.0002` copies the rows into the Walls tables. The guardian tables are left in place so you can roll back. Remove them later with `python manage.py walls_drop_guardian_tables --yes`. |

Things that keep working without changes:

- `GUARDIAN_*` settings are read as a fallback for the matching `WALLS_*`
  setting. `ANONYMOUS_USER_NAME` is unchanged.
- `{% load guardian_tags %}` still loads the `get_obj_perms` tag.
- `GuardianError`, `GuardianUserMixin` and `GuardianGroupMixin` remain as
  aliases.

If a third-party package imports `guardian` by name, add this at the top of
your settings module and its imports will resolve to Walls:

```python
import walls.guardian_alias

walls.guardian_alias.install()
```

See [Differences from django-guardian](#differences-from-django-guardian) for
the short list of things that are not the same.

## Granting and checking permissions

The API is guardian's:

```python
from walls.shortcuts import assign_perm, remove_perm, get_objects_for_user, get_perms

assign_perm("matters.view_matter", user, matter)
assign_perm("matters.change_matter", deal_team_group, matter)

user.has_perm("matters.view_matter", matter)                  # True
get_perms(user, matter)                                        # ["view_matter", ...]
get_objects_for_user(user, "matters.view_matter")              # queryset of matters
remove_perm("matters.view_matter", user, matter)
```

For the best performance give busy models their own permission tables, exactly
as with guardian:

```python
from walls.models import GroupObjectPermissionBase, UserObjectPermissionBase

class MatterUserObjectPermission(UserObjectPermissionBase):
    content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)

class MatterGroupObjectPermission(GroupObjectPermissionBase):
    content_object = models.ForeignKey(Matter, on_delete=models.CASCADE)
```

Three shortcuts are new. Each is a single statement however many permissions
are involved:

```python
from walls.shortcuts import assign_perms, remove_perms, set_perms

assign_perms(["view_matter", "change_matter"], user, matter)
remove_perms(["change_matter"], user, matter)
set_perms(["view_matter"], user, matter)   # exactly these; anything else is revoked
```

## Ethical walls

A wall never grants anything. It only takes access away, and it wins over a
direct grant, a grant through a group, and a model-level permission.

There are two kinds, matching the two things a conflicts team asks for:

| Kind | Meaning | Typical use |
| --- | --- | --- |
| **Screen** (`Wall.Kind.EXCLUDE`) | The listed users and groups are kept out. Everybody else is unaffected. | A lateral hire who acted for the other side. |
| **Restricted** (`Wall.Kind.INCLUDE`) | Only the listed users and groups may enter. Everybody else is kept out, whatever they were granted. | A confidential deal team; an internal investigation; a client's outside-counsel guideline. |

```python
from walls import barriers

# Keep one lawyer (or a whole group) away from a matter.
barriers.screen(
    "Lateral hire - Acme v. Beta",
    parties=[lateral_hire, conflicted_group],
    objects=[acme_matter],
    reason="Acted for Beta at previous firm",
    reference="CONF-2291",
)

# Only the deal team may see the matter, whatever else anyone was granted.
barriers.restrict("Project Falcon", parties=[deal_team], objects=[falcon_matter])
```

Points worth knowing:

- **Groups are negative groups.** Listing a group covers every member, now and
  later. Membership is evaluated at query time, so adding someone to the group
  is enough.
- **Being listed on a restricted wall is not a grant.** A listed party still
  needs a permission; the wall only stops everybody else.
- **Walls can be scoped to permissions.** Leave `permissions` empty and the
  wall blocks everything, including read. List permissions and only those are
  blocked.
- **Walls can be timed.** `starts_at`, `expires_at` and `is_active` decide
  whether a wall is in force.

### Legal holds

A restricted wall with no parties, scoped to the permissions that alter data,
is a legal hold: nobody may change or delete the objects, but they stay
readable.

```python
barriers.hold(
    "Litigation hold - Acme",
    objects=[acme_matter],
    permissions=["matters.change_matter", "matters.delete_matter"],
)
```

### Where walls are applied

Automatically, in everything built on the checker: `user.has_perm(perm, obj)`,
`ObjectPermissionChecker`, `get_perms`, `get_objects_for_user`,
`get_users_with_perms`, the view mixins and decorators, and the admin's
permitted-objects filter.

If your project composes its own permission queries, apply walls with one
call. No query is executed until the queryset is:

```python
visible = barriers.exclude_walled(Matter.objects.filter(...), request.user, "view_matter")

if barriers.is_walled(request.user, matter, "view_matter"):
    raise PermissionDenied
```

`get_user_perms` and `get_group_perms` report the stored grants as they are, so
an administrator can still see and edit the grants of someone behind a wall.

### Cascades

Protecting a parent can protect its children. Declare the link once, for
example in `AppConfig.ready()`:

```python
barriers.register_cascade(Document, Matter, via="matter")
```

A wall around a matter now also covers its documents, including documents
added later. `via` is an ORM lookup from the child to the parent, or a callable
that receives a subquery of walled parent keys and returns a `Q` on the child.
A scoped wall cascades for the child's own permissions: to freeze a matter's
documents, list `documents.change_document` on the wall.

### Superusers

Walls bind superusers unless `WALLS_SUPERUSER_BYPASSES_WALLS = True`.

One limit comes from Django itself: `user.has_perm()` answers `True` for an
active superuser before any backend is asked, so a wall cannot reach that one
call. The checker, the shortcuts and `walls.barriers` do apply walls to
superusers. To close the gap, put `walls.mixins.WalledSuperuserMixin` ahead of
`AbstractUser` in your user model.

### Asking why

```python
barriers.explain(user, matter, "matters.view_matter")
# {"allowed": False, "granted": True, "sources": ["group:Litigation"],
#  "walled": True, "walls": [<Wall: Lateral hire - Acme v. Beta>]}

barriers.walls_between(user, matter)       # the walls in the way
get_users_with_perms(matter)               # who can still reach it, walls applied
```

### Admin

Walls and the audit trail are registered in the Django admin. The wall list
shows a warning when `WALLS_ENFORCE_WALLS` is off, because walls are then
stored but not applied.

## Audit trail

`walls.models.AuditEvent` is an append-only record. Each event stores the
actor, the action, the wall, the user or group concerned, the object and the
permission, with text copies that stay readable after any of them is deleted.

- Wall changes (created, changed, deleted, party added or removed, object
  protected or released) are always recorded. Turn this off with
  `WALLS_AUDIT_WALLS = False`.
- Grants and revocations are recorded when `WALLS_AUDIT_GRANTS = True`. It is
  off by default because it adds one insert per grant.

Tell Walls who is acting:

```python
MIDDLEWARE = [..., "walls.middleware.AuditActorMiddleware"]   # after AuthenticationMiddleware
```

or, outside a request:

```python
from walls import audit

with audit.actor(request.user):
    wall.add_parties(lateral_hire)
```

Changes made with `bulk_create` or `QuerySet.update` on the wall models send
no signals and are not recorded; use `Wall.add_parties`, `Wall.remove_parties`,
`Wall.protect` and `Wall.unprotect`.

## Performance

Measured against django-guardian 3.5.3 on PostgreSQL 16 with 200,000 rows per
model (median of nine runs, database on the same machine). The script and
method are in the `benchmarks/` directory of the
[Django-Walls repository](https://github.com/Open-Source-Legal/Django-Walls).

| Operation | guardian queries | guardian ms | Walls queries | Walls ms | Faster by |
| --- | ---: | ---: | ---: | ---: | ---: |
| `assign_perm` x 200, direct tables | 1,200 | 330 | 200 | 43 | 7.7x |
| `assign_perm` x 200, generic tables | 1,200 | 329 | 200 | 49 | 6.8x |
| 7 permissions on each of 100 objects | 4,200 | 1,088 | 100 | 50 | 21.8x |
| `get_perms`, first check of 200 objects | 400 | 453 | 200 | 386 | 1.2x |
| `get_objects_for_user`, 1 permission, user + groups | 1 | 20.8 | 1 | 3.6 | 5.7x |
| `get_objects_for_user`, 2 permissions required | 3 | 4.5 | 1 | 3.9 | 1.1x |
| `get_objects_for_user`, generic tables | 1 | 26.4 | 1 | 3.8 | 6.9x |
| Users and groups holding permissions on an object, with their permissions | 106 | 115 | 5 | 5.5 | 21x |

Query counts are exact. Timings depend on the machine; with a database on
another host, each query saved is also a network round trip saved.

How:

- **Lookups are remembered.** Permission ids and the permission model for each
  target model are resolved once per process, not on every call.
- **A grant is one statement.** `INSERT ... ON CONFLICT ... RETURNING` where
  the database supports it. Walls falls back to `get_or_create` when a
  permission model has a custom `save()` or `pre_save`/`post_save` receivers,
  so those keep running. `assign_perms` grants a whole set in one statement.
- **Lists start from the grants, not the table.** User and group grants are
  combined in one `IN (... UNION ALL ...)`. The database can then walk from
  the few grant rows to the objects through the primary key. An `OR` of two
  `IN` subqueries, which guardian builds, makes it test every row.
- **Generic tables keep the primary-key index usable.** The stored text key is
  converted to the target model's key type inside a guarded `CASE`. Guardian
  casts the outer key to text instead, which rules the index out.
- **Reports are batched.** `get_users_with_perms(attach_perms=True)` takes four
  queries however many users there are, where guardian takes two per user.
- **Auto-prefetch is per model.** Guardian loads a user's grants from every
  permission table in the project on the first check; Walls loads the model
  being checked.
- **Orphan cleanup** checks existence once per content type and batch, not
  once per row.

## Settings

Every `WALLS_<NAME>` setting falls back to `GUARDIAN_<NAME>`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `WALLS_ENFORCE_WALLS` | `True` | Apply ethical walls. When `False`, walls are stored but never consulted. |
| `WALLS_SUPERUSER_BYPASSES_WALLS` | `False` | Exempt superusers from walls. |
| `WALLS_AUDIT_WALLS` | `True` | Record wall changes. |
| `WALLS_AUDIT_GRANTS` | `False` | Record grants and revocations. |
| `WALLS_AUTO_PREFETCH` | `False` | Load a user's grants for a whole model on first check and keep them on the user object. |
| `ANONYMOUS_USER_NAME` | `"AnonymousUser"` | Username of the row that stands in for anonymous visitors. `None` disables it. |
| `WALLS_ANONYMOUS_USER_CACHE_TTL` | `0` | Seconds to cache that row. `-1` caches without expiry. |
| `WALLS_GET_INIT_ANONYMOUS_USER` | `"walls.management.get_init_anonymous_user"` | Function that builds the anonymous user. |
| `WALLS_GET_CONTENT_TYPE` | `"walls.ctypes.get_default_content_type"` | Function that maps an object to its content type. |
| `WALLS_USER_OBJ_PERMS_MODEL` / `WALLS_GROUP_OBJ_PERMS_MODEL` | Walls' generic models | Replace the generic permission models. |
| `WALLS_MONKEY_PATCH_USER` / `WALLS_MONKEY_PATCH_GROUP` | `True` | Add `add_obj_perm`, `del_obj_perm` (and `get_anonymous`) to the user and group models. |
| `WALLS_RENDER_403`, `WALLS_TEMPLATE_403`, `WALLS_RAISE_403` and the `404` equivalents | guardian's defaults | How the view helpers answer a denial. |

## Differences from django-guardian

Behaviour is the same unless listed here.

- **Fewer queries.** Tests that assert an exact query count around grants or
  checks may need a lower number.
- **Auto-prefetch is per model.** Guardian loads a user's grants on every model
  at once; Walls loads the model being checked. The store lives in
  `user._walls_perms_cache`; drop it with `walls.utils.evict_obj_perms_cache`.
- **Admin templates** live under `admin/walls/model/`. Grappelli-specific
  templates are not shipped.
- **Indexes.** The generic tables carry `(user, content_type, object_pk)` and
  `(content_type, object_pk)` indexes plus the unique constraint. Guardian's
  additional four-column index is covered by that constraint and is left out.
- **`GUARDIAN_LEGACY_GLOBAL_PERMS_GROUP_UNION`** is not supported. It restored
  behaviour that guardian itself classes as insecure.
- **Ethical walls are on by default.** With no walls defined they change no
  result. Set `WALLS_ENFORCE_WALLS = False` to skip the check entirely.

Guardian's own test-suite was run against Walls during development: 482 of its
505 tests pass unchanged. The other 23 assert the items above, or reach into
guardian's private helpers.

## Running the tests

```bash
python -m pytest walls/tests --ds=walls.tests.settings
```

SQLite in memory by default. To run against PostgreSQL:

```bash
WALLS_TEST_DATABASE_URL=postgres://user:password@localhost:5432/walls \
    python -m pytest walls/tests --ds=walls.tests.settings
```

The suite also runs inside a host project that installs `walls` and
`walls.testapp`.

## License

MIT.
