"""Constants used by the permissioning subsystem."""

from __future__ import annotations

UNREAD_GRANT_BATCH_SIZE = 10_000
"""How many grants ``manage.py remove_unread_grants`` deletes in one statement."""

REFERENCE_NOT_FOUND = "Resource not found or access denied."
"""One answer for a referenced row that is missing and one that is private."""

# A request looks up the rows behind a wall once and lists their IDs in its queries.
# Above this number the walls stay a subquery: see docs/permissioning/ethical_walls.md.
MAX_WALLED_IDS = 1000

WRITE_REFUSED = "write_refused"
READ_REFUSED = "read_refused"
OPENED = "opened"
MADE_PUBLIC = "made_public"
MADE_PRIVATE = "made_private"
GROUP_JOINED = "group_joined"
GROUP_LEFT = "group_left"
ACCOUNT_CHANGED = "account_changed"
MODERATOR_SET = "moderator_set"
MODERATOR_REMOVED = "moderator_removed"
CREDENTIAL_CHANGED = "credential_changed"
AUDIT_PRUNED = "audit_pruned"
AUDIT_ACTIONS = {
    WRITE_REFUSED: "Write refused",
    READ_REFUSED: "Read refused",
    OPENED: "Opened",
    MADE_PUBLIC: "Made public",
    MADE_PRIVATE: "Made private",
    GROUP_JOINED: "Person joined group",
    GROUP_LEFT: "Person left group",
    ACCOUNT_CHANGED: "Role or state of account changed",
    MODERATOR_SET: "Moderator appointed or changed",
    MODERATOR_REMOVED: "Moderator removed",
    CREDENTIAL_CHANGED: "Credential made, changed or revoked",
    AUDIT_PRUNED: "Old entries deleted",
}
"""``walls.AuditEvent.action`` of what this application adds, and how to show it. The
library has no action for any of these."""

ACCOUNT_FLAGS = ("is_superuser", "is_staff", "is_active")
"""What an account may do as a whole. A change of these is in the audit trail."""

MAX_REFUSALS_AT_ONCE = 100
"""How many different refusals one request can leave in the audit trail. Writes first."""

READ_REFUSED_ONCE_IN_SECONDS = 60 * 60
"""A page asks again and again for what it was refused. That is one entry in this time for
each person, object and kind of way in, so an agent does not hide behind its person."""

OPENED_MODELS = frozenset({"documents.document", "corpuses.corpus"})
"""What leaves an entry when somebody opens it, with ``AUDIT_OPENS``."""

OPENED_ONCE_IN_SECONDS = 60 * 60
"""The same for what a person opens. One page looks a document up many times."""

AUDIT_INSERT_BATCH_SIZE = 1_000

AUDIT_MAINTENANCE = "opencontracts.audit_maintenance"
"""The setting of PostgreSQL that lets a transaction delete from the audit trail. See
``users/migrations/0036_audit_trail_is_append_only.py``."""

AUDIT_PRUNE_BATCH_SIZE = 10_000

MAX_WAY_IN_LENGTH = 200
"""Of the path, tool or task that an entry of the audit trail names."""
