# Ethical walls

An ethical wall (information barrier) keeps named people away from a matter.
It **takes access away** and overrides everything else in the permission
system: authorship, the public flag, a direct grant and a grant through a
group. Walls come from the Django Walls library ([README](https://github.com/Open-Source-Legal/Django-Walls#readme)); this page
covers how OpenContracts applies them.

> **Off by default.** Walls are stored and administered either way, but they
> are only applied when `WALLS_ENFORCE_WALLS=true`. With the setting off no
> permission query changes and none is added. Read
> [What is and is not covered](#what-is-and-is-not-covered) before turning it on.

## The two kinds of wall

| Kind | Effect | Typical use |
| --- | --- | --- |
| **Screen** | The listed users and groups are kept out. Everyone else is unaffected. | A lateral hire who acted for the other side. |
| **Restricted** | Only the listed users and groups may enter. Everyone else is kept out, whatever they were granted. | A confidential deal team; an internal investigation. |

- Listing a **group** covers every member, including people who join later.
  This is the "negative group" / exclude list.
- Being listed on a restricted wall is **not a grant**. A listed party still
  needs a permission; the wall only stops everybody else.
- A wall can be **limited to permissions**. With none listed it blocks
  everything, including read. A restricted wall with no parties that lists only
  `update_*` and `remove_*` permissions is a **legal hold**: the objects stay
  readable but nobody can change or delete them.
- A wall can have a start and an expiry, and can be switched off without being
  deleted.

## Putting up a wall

In the Django admin under **Walls → Ethical walls**, or in code:

```python
from walls import audit, barriers

with audit.actor(request.user):
    barriers.screen(
        "Lateral hire - Acme v. Beta",
        parties=[lateral_hire],          # users and/or groups
        objects=[acme_corpus],
        reason="Acted for Beta at previous firm",
        reference="CONF-2291",
    )
```

`barriers.restrict(...)` and `barriers.hold(...)` create the other kinds.
`Wall.add_parties`, `remove_parties`, `protect` and `unprotect` change an
existing wall.

### What to protect

Usually the **corpus**. A wall around a corpus also covers every document
filed in it, including documents filed later
(`opencontractserver/shared/services/authorization/ethical_walls.py::register_cascades`).
Annotations, relationships, notes and discussion threads follow, because their
visibility is derived from corpus and document READ.

A document filed in two corpuses is walled off if **either** corpus is.

A wall can also go around a **single document**. The corpus stays readable;
that document, its annotations, notes and relationships, and anything search
would return from it, are hidden. OpenContracts normally lets READ on a corpus
stand in for READ on the documents filed in it, so each of those paths applies
the document's wall explicitly (`ethical_walls.py::scoped_rows` /
`fenced_rows`, called from `corpuses.py`, `annotations.py`, `retrieval.py`,
`CorpusDocumentService` and `DocumentRelationshipService`).

A legal hold that should freeze a corpus's documents must list the document
permissions too (`documents.update_document`, `documents.remove_document`): a
permission-limited wall cascades for the child's own permissions.

## How it is enforced

Two functions decide almost all access, and both consult walls:

- `shared/services/authorization/standard.py::authorized` builds the queryset
  predicate behind `Model.objects.visible_to_user(user)`.
- `shared/services/authorization/standard.py::can_access` answers
  `obj.user_can(user, permission)`.

The policy itself is in
`shared/services/authorization/ethical_walls.py`:

| Function | Use |
| --- | --- |
| `fenced(allowed, model, user, action)` | AND the wall onto an "allowed" `Q` for `model`. |
| `scoped(allowed, user, corpus=..., document=...)` | Drop rows whose corpus or document is walled off. For rules that show a row for a reason of its own, such as "the user wrote it", and for rules where corpus READ stands in for document READ. |
| `fenced_rows(rows, user)` / `scoped_rows(rows, user, ...)` | The same two, applied to a queryset. |
| `walled(user, instance, permission)` | Single-object check. |

A new visibility rule that does not go through `authorized` must call one of
these. `opencontractserver/tests/permissioning/test_ethical_walls.py` shows
the expected behaviour for each surface.

## What is and is not covered

**Covered** when enforcement is on:

- Corpuses and documents, for reads and writes, through both
  `visible_to_user` and `user_can`.
- Rows whose rule requires corpus or document READ: annotations,
  relationships, notes, discussion threads, document relationships, and
  corpus document listings (`CorpusDocumentService`, both variants).
- Search: the retrieval scope every search surface starts from
  (`BaseService.filter_retrievable`).
- Exports: the documents a corpus export may include.
- A screened user's **own** notes, threads, private chats and chat messages
  on the walled matter. Authorship does not reach back over the wall.
- `@`-mention search.
- GraphQL, MCP and agent tools, to the extent that they resolve access through
  the functions above, which the service-layer rule requires.

**Not covered:**

- **Work that runs without a user.** Ingestion, embedding, analysis and other
  background pipelines read documents as the system. A wall does not stop
  processing; it stops people.
- **Copies made before the wall went up.** Exports, downloaded files,
  notifications already sent, and anything a user saved elsewhere.
- **The `myPermissions` field** reports stored grants. A walled object is not
  returned in the first place, so this only matters to code that fetches an
  object some other way.
- **`user.has_perm()` for superusers.** Django answers `True` for an active
  superuser before any backend is asked. OpenContracts does not use that call
  for data access (superusers get no blanket data access), so walls bind
  superusers here. Set `WALLS_SUPERUSER_BYPASSES_WALLS=true` to exempt them.
- **Site administration.** Whoever can edit walls in the admin can lift one.
  That change is recorded in the audit trail.

Treat the first deployment with enforcement on as a rollout: put up a wall
around a test corpus and check each surface your users rely on.

## Cost

With enforcement **off**: none.

With enforcement **on**:

- List queries carry one extra `NOT IN` subquery per model they filter. With
  no walls defined the subquery is empty.
- A single-object check costs one extra indexed query. When the caller passes
  its request (GraphQL resolvers do), the answer is remembered per object and
  permission for that request.

## Audit trail

Every wall change is recorded in `walls.AuditEvent` (admin: **Walls → Audit
events**, read-only): who made it, when, which wall, which user or group,
which object. Events stay readable after the wall, user or group they mention
is deleted.

Changes made in the admin are attributed to the signed-in administrator. In
code, wrap the change in `walls.audit.actor(user)`.

Setting `WALLS_AUDIT_GRANTS=true` also records every permission grant and
revocation. It is off by default because it adds an insert per grant.

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `WALLS_ENFORCE_WALLS` | `false` | Apply walls. |
| `WALLS_SUPERUSER_BYPASSES_WALLS` | `false` | Exempt superusers. |
| `WALLS_AUDIT_GRANTS` | `false` | Also audit grants and revocations. |
