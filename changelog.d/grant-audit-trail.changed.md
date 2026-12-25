- **Every grant and revocation of object permissions is now recorded in
  `walls.AuditEvent`, with the person who made it.** `WALLS_AUDIT_GRANTS` is on by
  default; set it to `false` to go back. It writes one extra INSERT for each change, and
  nothing deletes old entries.
  - The entries had no author. Requests now name their user, also with a token
    (`config/middleware.py::CurrentRequestMiddleware`), and so do sockets, MCP calls,
    worker uploads and the Celery tasks that any of them queue
    (`opencontractserver/shared/audit_actor.py`).
  - `opencontractserver/utils/permissioning.py::copy_grants`, which gives a new version of
    a document the grants of the old one, bypassed the audit trail.
  - `set_permissions_for_obj_to_user` removed and wrote every grant again. It now writes
    the difference. Saving the same grants records nothing, and replacing them takes 2 to
    6 queries instead of 11 or more.
- Tools, tasks and REST views that refuse an operation now log it
  (`Access denied: user=…`), like the GraphQL mutations do.
