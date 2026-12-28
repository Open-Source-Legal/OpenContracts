"""Shared authorization rules. Domain services choose the operation and own side effects."""

from django.core.exceptions import ValidationError

from opencontractserver.shared import refusals
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.types.enums import PermissionTypes

from .actions import VERBS

_MALFORMED_KEY = (ValueError, TypeError, OverflowError)


def log_denial(user, subject, action, *, pk=None):
    """Record a refused operation, by ID only. ``explain_access`` tells the reason.

    ``subject`` is the row. It is the model for what concerns none of its rows, such as
    creating one, and together with ``pk`` for a row that was not looked up. A refused
    write goes into the audit trail as well (``refusals``). ``user`` may be an ID.
    """
    if pk is not None and refusals.as_key(subject, pk) is not None:
        log_attempt(user, subject, pk, action, in_any_case=True)
        return
    model, pk = (
        (subject, None) if isinstance(subject, type) else (type(subject), subject.pk)
    )
    user_id = getattr(user, "pk", user)
    refusals.write_line(user_id, getattr(action, "value", action), model, pk)
    if action != PermissionTypes.READ:
        refusals.record(user_id, model, pk, codename(model, action))


def log_attempt(user, model, pk, action, *, among=None, in_any_case=False):
    """``log_denial`` for a write that asked for ``pk`` among the rows it may change.

    It found none, and must not find out whether there is such a row: that would show in
    the time it takes. The audit trail looks it up when the answer is out, and leaves
    missing rows out. The log has a line for each. ``among`` are the rows that somebody
    could change this way, if that is not all of them. ``in_any_case`` is for a person who
    may change none of them. Then a missing row leaves an entry without an object.
    """
    pk, user_id = refusals.as_key(model, pk), getattr(user, "pk", user)
    if pk is not None:
        refusals.write_line(user_id, getattr(action, "value", action), model, pk)
        refusals.record_attempt(
            user_id,
            model,
            pk,
            codename(model, action),
            among=among,
            in_any_case=in_any_case,
        )


def one_of(rows, pk, user, action, *, among=None, required=False):
    """The row with this ID among ``rows``, the ones that ``user`` may do ``action`` to.

    ``None`` if it is not among them, or with ``required`` what ``rows.get`` raises. The
    answer is the same for a missing row and a forbidden one, and takes as long.
    ``among`` is for ``log_attempt``.
    """
    try:
        row = rows.filter(pk=pk).first()
    except _MALFORMED_KEY:
        row = None
    else:
        if row is None:
            log_attempt(user, rows.model, pk, action, among=among)
    if row is None and required:
        name = rows.model._meta.object_name
        raise rows.model.DoesNotExist(f"{name} matching query does not exist.")
    return row


def codename(model, action):
    """The permission on ``model`` that ``action`` takes, as the audit trail has it."""
    if action == PermissionTypes.EDIT:
        action = PermissionTypes.UPDATE
    verb = VERBS.get(action) or str(getattr(action, "value", action)).lower()
    return f"{verb}_{model._meta.model_name}"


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
            found = rows.prefetch_related(None).filter(pk=pk).first()
        except _MALFORMED_KEY:
            return None
        if found is None:
            read = codename(manager.model, PermissionTypes.READ)
            refusals.not_found(getattr(user, "pk", user), manager.model, pk, read)
        return found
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
