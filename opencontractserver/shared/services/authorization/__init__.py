"""Shared authorization rules. Domain services choose the operation and own side effects."""

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes

_MALFORMED_KEY = (ValueError, TypeError, OverflowError)


def is_readable(manager, pk, user):
    """Whether ``lookup`` finds the row, without loading it.

    For checks that are repeated and discard the row. Loading a document also
    prefetches its annotations, notes and relationships.
    """
    rows = without_tree_walk(manager.visible_to_user(user))
    try:
        return rows.filter(pk=pk).exists()
    except _MALFORMED_KEY:
        return False


def lookup(manager, pk, user, permission=None, *, request=None):
    """Keep missing and inaccessible keys indistinguishable. Writes need their own action.

    One row needs neither the walk over its whole tree nor the prefetches that
    save queries on a list of documents. Its relations load when they are read.
    """
    if pk is None:
        return None
    if permission is None or permission == PermissionTypes.READ:
        if not hasattr(manager, "visible_to_user"):
            raise TypeError(
                f"{manager.model.__name__} manager does not implement visible_to_user()."
            )
        rows = without_tree_walk(manager.visible_to_user(user))
        try:
            return rows.prefetch_related(None).filter(pk=pk).first()
        except _MALFORMED_KEY:
            return None
    try:
        instance = without_tree_walk(manager.all()).get(pk=pk)
    except (manager.model.DoesNotExist, *_MALFORMED_KEY):
        return None
    return (
        instance
        if manager.user_can(user, instance, permission, request=request)
        else None
    )
