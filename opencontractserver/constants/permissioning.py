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
MADE_PUBLIC = "made_public"
MADE_PRIVATE = "made_private"
GROUP_JOINED = "group_joined"
GROUP_LEFT = "group_left"
ACCOUNT_CHANGED = "account_changed"
AUDIT_ACTIONS = {
    WRITE_REFUSED: "Write refused",
    MADE_PUBLIC: "Made public",
    MADE_PRIVATE: "Made private",
    GROUP_JOINED: "Person joined group",
    GROUP_LEFT: "Person left group",
    ACCOUNT_CHANGED: "Role or state of account changed",
}
"""``walls.AuditEvent.action`` of what this application adds, and how to show it. The
library has no action for any of these."""

ACCOUNT_FLAGS = ("is_superuser", "is_staff", "is_active")
"""What an account may do as a whole. A change of these is in the audit trail."""

MAX_REFUSALS_AT_ONCE = 100
"""How many different refused writes one request can leave in the audit trail."""
