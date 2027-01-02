"""Finding rows for somebody: one, or a batch that is wanted whole or not at all."""

from django.core.exceptions import ValidationError

from opencontractserver.documents.models import Document
from opencontractserver.shared import refusals
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes

from . import MALFORMED_KEY, codename, not_found, opened, refused
from .corpuses import covered_documents
from .policies import allowed, can


def is_readable(manager, pk, user, *, attempt=True):
    """Whether ``lookup`` finds the row, without loading it."""
    if pk is None:
        return False
    rows = without_tree_walk(manager.visible_to_user(user))
    try:
        found = rows.filter(pk=pk).exists()
    except MALFORMED_KEY:
        return False
    if attempt:
        (opened if found else not_found)(user, manager.model, pk)
    return found


def find(rows, pk, user):
    """``lookup`` among ``rows``, the ones that ``user`` can read where they ask. For a
    row that more than its ID leads to, or that comes with others."""
    try:
        row = rows.filter(pk=pk).first()
    except MALFORMED_KEY:
        return None
    if row is None:
        not_found(user, rows.model, pk)
    else:
        opened(user, rows.model, row.pk)
    return row


def lookup(manager, pk, user, permission=None, *, attempt=True, wanted_for=None):
    """Keep missing and inaccessible keys indistinguishable. Writes need their own action.

    The row is looked up among those that ``user`` can read, whatever it is wanted for. So
    a missing one and a hidden one take the same query, and nothing more. Only somebody who
    can read it waits for the answer about the change.

    One row needs neither the walk over its whole tree nor the prefetches that
    save queries on a list of documents. Its relations load when they are read.

    The audit trail names a row that the person asked for and cannot read, or a document or
    corpus that they opened. With ``attempt=False`` it does not: for a row that nobody asked for, such as the corpus of
    a thread, whose title is shown if it can be.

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
        if found is not None and attempt:
            opened(user, model, found.pk)
        elif attempt:
            not_found(user, model, pk)
            if wanted_for is not None and model is Document:
                refusals.not_found(
                    getattr(user, "pk", user),
                    model,
                    pk,
                    codename(model, wanted_for),
                    among=covered_documents(user),
                )
        return found
    if found is None:
        refused(user, model, permission, pk=pk)
    elif not can(user, found, permission, readable=True):
        refused(user, found, permission)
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
        if permission == PermissionTypes.READ:
            opened(user, manager.model, *found)
        return rows
    if permission == PermissionTypes.READ:
        for pk in wanted - found:
            user_id = getattr(user, "pk", user)
            refusals.write_line(user_id, permission.value, manager.model, pk)
            not_found(user, manager.model, pk)
        return None
    for pk in wanted - found:
        refused(user, manager.model, permission, pk=pk)
    return None
