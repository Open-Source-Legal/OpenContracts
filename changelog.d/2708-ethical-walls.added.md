- **Ethical walls (information barriers), off by default (#2708).** A wall
  takes access away and overrides authorship, the public flag, and direct and
  group grants. See `docs/permissioning/ethical_walls.md`.
  - Kinds: a *screen* keeps the listed users and groups out (a group is a
    negative group / exclude list); a *restricted* wall admits only the listed
    parties; a wall limited to `update_*` / `remove_*` permissions is a legal
    hold. Walls can be timed and switched off without being deleted.
  - Models `walls.Wall`, `walls.WallParty`, `walls.WallObject`, and an
    append-only `walls.AuditEvent` trail of every wall change; all four are in
    the Django admin (the audit trail read-only).
  - Enforcement: `opencontractserver/shared/services/authorization/ethical_walls.py`,
    called from `standard.py::authorized` and `standard.py::can_access`, so
    `visible_to_user` and `user_can` both honour walls. A wall around a corpus
    cascades to the documents filed in it; annotations, relationships, notes
    and threads follow. A screened user's own notes, chats, threads and
    messages on the walled matter are hidden too
    (`ethical_walls.py::scoped`, used in `annotations.py::readable_notes` and
    `discussions.py::conversations` / `messages`). Mention search is fenced
    (`mentions.py`).
  - Settings (environment): `WALLS_ENFORCE_WALLS` (default `false`),
    `WALLS_SUPERUSER_BYPASSES_WALLS` (default `false`), `WALLS_AUDIT_GRANTS`
    (default `false`). With enforcement off no permission query changes and
    none is added.
  - Tests: `opencontractserver/tests/permissioning/test_ethical_walls.py`,
    `walls/tests/`.
