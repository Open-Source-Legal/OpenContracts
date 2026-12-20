"""Action bundles and Guardian names shared by storage, checks and projection."""

from opencontractserver.types.enums import PermissionTypes as P

VERBS = {
    P.CREATE: "create",
    P.READ: "read",
    P.UPDATE: "update",
    P.DELETE: "remove",
    P.COMMENT: "comment",
    P.PERMISSION: "permission",
    P.PUBLISH: "publish",
}
CRUD = frozenset((P.CREATE, P.READ, P.UPDATE, P.DELETE))
ALL = frozenset(VERBS)
INHERITED = CRUD | {P.COMMENT}


def expand_grants(permissions):
    """Expand stored bundles. EDIT is an alias for checks only."""
    requested = set(permissions)
    if P.ALL in requested:
        return ALL
    if P.CRUD in requested:
        requested.update(CRUD)
    return requested


def allows(granted, action, *, all_actions=ALL):
    if action == P.ALL:
        return all_actions <= granted
    if action == P.CRUD:
        return CRUD <= granted
    return (P.UPDATE if action == P.EDIT else action) in granted


def from_codenames(codenames, model_name):
    return {
        action for action, verb in VERBS.items() if f"{verb}_{model_name}" in codenames
    }
