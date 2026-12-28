"""Roles for site administration and creator-only operations.

``site_admin`` and ``is_creator`` only answer. Before a write, ask ``administers``,
``authored`` or ``own_row``, which leave a record if they refuse.
"""

from opencontractserver.shared.user_can_mixin import is_deactivated

from . import log_denial, one_of
from .ethical_walls import fence


def site_admin(user) -> bool:
    """Whether ``user`` runs this installation. Never a data READ bypass.

    Covers global settings and automation, workers, categories and badges,
    moderation, and the repair of what a parser got wrong. The one place that says
    who holds the role, so a query cannot ask for it: fetch the rows and ask here.
    """
    return bool(getattr(user, "is_superuser", False)) and not is_deactivated(user)


def is_authority_admin(user) -> bool:
    """Whether ``user`` may administer the registry of authorities, which is global.

    A superuser for now. A role of its own for law librarians would go here, and
    only here.
    """
    return bool(user and getattr(user, "is_authenticated", False) and site_admin(user))


def is_creator(user, row) -> bool:
    """Some actions require actual authorship even when UPDATE is delegated."""
    if user is None or user.pk is None or is_deactivated(user):
        return False
    return row.creator_id == user.pk


def owned_rows(rows, user, *, admins=False):
    """The rows ``user`` created, except those behind an ethical wall.

    For what stays with the author even when UPDATE is delegated. ``admins``
    lets site administrators in as well, for tokens and workers. A wall stops
    them like anyone else.
    """
    if not getattr(user, "is_authenticated", False) or is_deactivated(user):
        return rows.none()
    if not (admins and site_admin(user)):
        rows = rows.filter(creator=user)
    return rows.filter(fence(rows.model, user))


def administers(user, subject, action, *, pk=None) -> bool:
    """``site_admin`` before a write. The other arguments are for ``log_denial``."""
    allowed = site_admin(user)
    if not allowed:
        log_denial(user, subject, action, pk=pk)
    return allowed


def authored(user, row, action) -> bool:
    """``is_creator`` before a write that stays with the author."""
    allowed = is_creator(user, row)
    if not allowed:
        log_denial(user, row, action)
    return allowed


def own_row(rows, pk, user, action, *, admins=False, among=None):
    """The row of ``owned_rows`` with this ID, before a write. ``None`` if there is none.

    ``among`` is for ``log_attempt``.
    """
    return one_of(owned_rows(rows, user, admins=admins), pk, user, action, among=among)
