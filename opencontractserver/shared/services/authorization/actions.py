"""Action bundles and Walls names shared by storage, checks and projection."""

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


def components(action, *, all_actions=ALL):
    """The single actions that a check for ``action`` asks for, all of them."""
    bundles = {P.ALL: all_actions, P.CRUD: CRUD, P.EDIT: frozenset({P.UPDATE})}
    return bundles.get(action, frozenset({action}))


def allows(granted, action, *, all_actions=ALL):
    return components(action, all_actions=all_actions) <= granted


def from_codenames(codenames, model_name):
    return {
        action for action, verb in VERBS.items() if f"{verb}_{model_name}" in codenames
    }
