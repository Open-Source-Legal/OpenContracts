"""Finding rows for somebody: one, or a batch that is wanted whole or not at all."""

from django.core.exceptions import ValidationError

from opencontractserver.documents.models import Document
from opencontractserver.shared import refusals
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes

from . import MALFORMED_KEY, codename, log_attempt, log_denial
from .corpuses import covered_documents
from .policies import allowed, can_change


def is_readable(manager, pk, user):
    """Whether ``lookup`` finds the row, without loading it."""
    rows = without_tree_walk(manager.visible_to_user(user))
    try:
        return rows.filter(pk=pk).exists()
    except MALFORMED_KEY:
        return False


def lookup(manager, pk, user, permission=None, *, wanted_for=None):
    """Keep missing and inaccessible keys indistinguishable. Writes need their own action.

    The row is looked up among those that ``user`` can read, whatever it is wanted for. So
    a missing one and a hidden one take the same query, and nothing more. Only somebody who
    can read it waits for the answer about the change.

    One row needs neither the walk over its whole tree nor the prefetches that
    save queries on a list of documents. Its relations load when they are read.

    ``wanted_for`` is for the audit trail, with a lookup by READ. It says what a mutation is
    about to do. That is what somebody was refused who reads the document through its
    corpus, while the mutation takes a grant on the document itself.
    """
    if pk is None:
        return None
    model = manager.model
    if not hasattr(manager, "visible_to_user"):
        raise TypeError(
            f"{model.__name__} manager does not implement visible_to_user()."
        )
    rows = without_tree_walk(manager.visible_to_user(user))
    try:
        found = rows.prefetch_related(None).filter(pk=pk).first()
    except MALFORMED_KEY:
        return None
    if permission is None or permission == PermissionTypes.READ:
        if found is None:
            user_id = getattr(user, "pk", user)
            read = codename(model, PermissionTypes.READ)
            refusals.not_found(user_id, model, pk, read)
            if wanted_for is not None and model is Document:
                refusals.not_found(
                    user_id,
                    model,
                    pk,
                    codename(model, wanted_for),
                    among=covered_documents(user),
                )
        return found
    if found is None:
        log_attempt(user, model, pk, permission)
    elif not can_change(user, found, permission):
        log_denial(user, found, permission)
        return None
    return found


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
