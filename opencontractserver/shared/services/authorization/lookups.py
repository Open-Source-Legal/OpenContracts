"""Finding rows for somebody: one, or a batch that is wanted whole or not at all."""

from django.core.exceptions import ValidationError

from opencontractserver.shared import refusals
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes

from . import MALFORMED_KEY, codename, log_attempt, log_denial
from .policies import allowed


def is_readable(manager, pk, user):
    """Whether ``lookup`` finds the row, without loading it."""
    rows = without_tree_walk(manager.visible_to_user(user))
    try:
        return rows.filter(pk=pk).exists()
    except MALFORMED_KEY:
        return False


def lookup(manager, pk, user, permission=None):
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
            found = rows.prefetch_related(None).filter(pk=pk).first()
        except MALFORMED_KEY:
            return None
        if found is None:
            read = codename(manager.model, PermissionTypes.READ)
            refusals.not_found(getattr(user, "pk", user), manager.model, pk, read)
        return found
    try:
        instance = without_tree_walk(manager.all()).get(pk=pk)
    except (manager.model.DoesNotExist, *MALFORMED_KEY):
        return None
    if manager.user_can(user, instance, permission):
        return instance
    log_denial(user, instance, permission)
    return None


def lookup_all(manager, pks, user, permission):
    """The rows with ``pks``, or None unless ``user`` may do this to every one of them.

    ``lookup`` for a batch that is carried out whole or not at all.
    """
    rows = without_tree_walk(manager.all())
    try:
        rows = rows.filter(pk__in=pks)
        found = set(allowed(rows, user, permission).values_list("pk", flat=True))
        wanted = {manager.model._meta.pk.to_python(pk) for pk in pks}
    except (ValidationError, *MALFORMED_KEY):
        return None
    if found == wanted:
        return rows
    if permission == PermissionTypes.READ:
        user_id = getattr(user, "pk", user)
        read = codename(manager.model, permission)
        for pk in wanted - found:
            refusals.write_line(user_id, permission.value, manager.model, pk)
            refusals.not_found(user_id, manager.model, pk, read)
        return None
    for pk in wanted - found:
        log_attempt(user, manager.model, pk, permission)
    return None
