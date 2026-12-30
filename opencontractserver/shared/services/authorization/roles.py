"""Roles for site administration and creator-only operations.

``site_admin``, ``is_creator`` and ``owns`` only answer. Before a write, ask
``administers``, ``authored`` or ``own_row``, which leave a record if they refuse.
"""

from django.contrib.auth.models import Permission
from django.db.models import Q

from opencontractserver.shared.user_can_mixin import is_deactivated
from opencontractserver.types.enums import PermissionTypes as P

from . import one_of, refused
from .ethical_walls import fence, walled


def site_admin(user) -> bool:
    """Whether ``user`` runs this installation. Never a data READ bypass.

    Covers global settings and automation, workers, categories and badges,
    moderation, and the repair of what a parser got wrong. The one place that says
    who holds the role, so a query cannot ask for it: fetch the rows and ask here.
    """
    return bool(getattr(user, "is_superuser", False)) and not is_deactivated(user)


def may_do_more(account, user) -> bool:
    """Whether the admin site lets ``account`` do something that ``user`` may not.

    Goes by the rights that ``account`` holds, also while it is deactivated.
    """
    if site_admin(user):
        return False
    if account.is_superuser:
        return True
    held = Permission.objects.filter(Q(user=account) | Q(group__user=account))
    names = held.values_list("content_type__app_label", "codename")
    own = user.get_all_permissions()
    return any(f"{app}.{codename}" not in own for app, codename in names)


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


def owned_rows(rows, user, action=P.READ, *, admins=False):
    """The rows ``user`` created, except those behind an ethical wall.

    For what stays with the author even when UPDATE is delegated. ``admins``
    lets site administrators in as well, for tokens and workers. A wall stops
    them like anyone else.

    Say with ``action`` if the rows are to be changed. A legal hold leaves READ, and
    stops every change: also one that takes another right, such as PERMISSION, stops at
    a hold that names UPDATE alone.
    """
    if not getattr(user, "is_authenticated", False) or is_deactivated(user):
        return rows.none()
    if not (admins and site_admin(user)):
        rows = rows.filter(creator=user)
    return rows.filter(*(fence(rows.model, user, each) for each in _held(action)))


def _held(action):
    """What a wall may name to stop ``action`` on what stays with the author."""
    return {action} if action == P.READ else {P.UPDATE, action}


def administers(user, subject, action, *, pk=None) -> bool:
    """``site_admin`` before a write. The other arguments are for ``refused``."""
    allowed = site_admin(user)
    if not allowed:
        refused(user, subject, action, pk=pk, in_any_case=True)
    return allowed


def owns(user, row, action, *, admins=False) -> bool:
    """``owned_rows`` for one loaded row."""
    allowed = is_creator(user, row) or (admins and site_admin(user))
    return allowed and not any(walled(user, row, each) for each in _held(action))


def authored(user, row, action) -> bool:
    """``owns`` before a write that stays with the author."""
    allowed = owns(user, row, action)
    if not allowed:
        refused(user, row, action)
    return allowed


def own_row(rows, pk, user, action, *, admins=False, among=None):
    """The row of ``owned_rows`` with this ID, before a write. ``None`` if there is none.

    ``among`` is for ``refused``.
    """
    own = owned_rows(rows, user, action, admins=admins)
    return one_of(own, pk, user, action, among=among)
