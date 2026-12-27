"""Shared authorization rules. Domain services choose the operation and own side effects."""

import logging

from django.core.exceptions import ValidationError

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes

logger = logging.getLogger(__name__)

_MALFORMED_KEY = (ValueError, TypeError, OverflowError)


def log_denial(user, row, action):
    """Record a refused operation, by ID only. ``explain_access`` tells the reason."""
    logger.info(
        "Access denied: user=%s action=%s object=%s:%s",
        getattr(user, "pk", user),
        getattr(action, "value", action),
        row._meta.label,
        row.pk,
    )


def is_readable(manager, pk, user):
    """Whether ``lookup`` finds the row, without loading it."""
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
    if manager.user_can(user, instance, permission, request=request):
        return instance
    log_denial(user, instance, permission)
    return None


def lookup_all(manager, pks, user, permission):
    """The rows with ``pks``, or None unless ``user`` may do this to every one of them.

    ``lookup`` for a batch that is carried out whole or not at all.
    """
    from .policies import allowed

    rows = without_tree_walk(manager.all())
    try:
        rows = rows.filter(pk__in=pks)
        found = set(allowed(rows, user, permission).values_list("pk", flat=True))
        wanted = {manager.model._meta.pk.to_python(pk) for pk in pks}
    except (ValidationError, *_MALFORMED_KEY):
        return None
    if found == wanted:
        return rows
    for row in rows.exclude(pk__in=found):
        log_denial(user, row, permission)
    return None
