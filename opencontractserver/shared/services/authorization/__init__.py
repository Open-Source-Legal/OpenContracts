"""Shared authorization rules. Domain services choose the operation and own side effects."""

from opencontractserver.shared import refusals
from opencontractserver.types.enums import PermissionTypes

from .actions import VERBS

MALFORMED_KEY = (ValueError, TypeError, OverflowError)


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
    elif pk is not None:
        refusals.not_found(user_id, model, pk, codename(model, action))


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


def not_found(user, model, *pks):
    """``user`` asked for these rows by ID and could not read them, or there are none.

    ``lookups`` says this itself. It is for a query that looks for several rows or asks
    for more than READ. The audit trail finds out later which of them are hidden. So it
    does no harm to say this of a row that ``user`` can read, where the answer does not
    tell, such as an empty list of the messages in a thread.
    """
    for pk in pks:
        refusals.not_found(
            getattr(user, "pk", user), model, pk, codename(model, PermissionTypes.READ)
        )


def none_of(rows, user):
    """``not_found`` for a name such as an address. ``rows`` are all that it can mean,
    whoever may read them."""
    read = codename(rows.model, PermissionTypes.READ)
    refusals.none_of(getattr(user, "pk", user), rows, read)


def log_unseen(user, model, pks, action=PermissionTypes.READ, *, among=None):
    """For a write that did not find these rows among those it can use, because of READ.

    It leaves them out, or fails, and says no more than that. The audit trail looks up
    afterwards which of them exist and are hidden from ``user``. The others were not
    refused: they are missing, or do not belong where they were looked for. So the log has
    no line for any of them.

    With ``among`` it is about the rows that the person can read, but not in the way that
    ``action`` takes: a document through its corpus (``corpuses.py::covered_documents``).
    """
    user_id, permission = getattr(user, "pk", user), codename(model, action)
    refusals.record_unseen(user_id, model, pks, permission, among=among)


def one_of(rows, pk, user, action, *, among=None, required=False):
    """The row with this ID among ``rows``, the ones that ``user`` may do ``action`` to.

    ``None`` if it is not among them, or with ``required`` what ``rows.get`` raises. The
    answer is the same for a missing row and a forbidden one, and takes as long.
    ``among`` is for ``log_attempt``.
    """
    try:
        row = rows.filter(pk=pk).first()
    except MALFORMED_KEY:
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


def may(user, row, action, attempt=True):
    """Whether ``user`` may do this to ``row``. Leaves a record of a refusal, as lookups do.

    ``attempt=False`` only asks, for instance to show or hide a button.
    """
    allowed = row.user_can(user, action)
    if attempt and not allowed:
        log_denial(user, row, action)
    return allowed
