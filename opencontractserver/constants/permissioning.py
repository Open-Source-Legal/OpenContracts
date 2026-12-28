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
"""``walls.AuditEvent.action`` of a refused write. The library has no action for it."""

MAX_REFUSALS_AT_ONCE = 100
"""How many different refused writes one request can leave in the audit trail."""
