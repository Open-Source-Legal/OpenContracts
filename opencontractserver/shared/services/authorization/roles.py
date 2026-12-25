"""Roles for site administration and creator-only operations."""

from .ethical_walls import fence


def site_admin(user) -> bool:
    """Whether ``user`` runs this installation. Never a data READ bypass.

    Covers global settings and automation, workers, categories and badges,
    moderation, and the repair of what a parser got wrong. The one place that says
    who holds the role, so a query cannot ask for it: fetch the rows and ask here.
    """
    return bool(getattr(user, "is_superuser", False))


def is_creator(user, row) -> bool:
    """Some actions require actual authorship even when UPDATE is delegated."""
    return user is not None and user.pk is not None and row.creator_id == user.pk


def owned_rows(rows, user, *, admins=False):
    """The rows ``user`` created, except those behind an ethical wall.

    For what stays with the author even when UPDATE is delegated. ``admins``
    lets site administrators in as well, for tokens and workers. A wall stops
    them like anyone else.
    """
    if not getattr(user, "is_authenticated", False):
        return rows.none()
    if not (admins and site_admin(user)):
        rows = rows.filter(creator=user)
    return rows.filter(fence(rows.model, user))
