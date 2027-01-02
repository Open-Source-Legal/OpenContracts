"""The rules about access. Inside this package, each question has one name.

Others ask ``BaseService`` or the service of an app. What they may import from here is listed
in ``tests/architecture/test_authorization_boundary.py``. ``policies.py`` says which rule decides
for a model.

* May they do this, by the whole rule of the model (``policies.py``)? ``visible``, ``allowed``
  and ``rights`` for many rows, ``can`` for one.
* Does the row itself give it to them, as author, by a grant or by the public flag
  (``standard.py``)? ``by_own_rights`` and ``rows_by_own_rights``, ``has_own_rights`` for one.
* Is it theirs, for what stays with an author (``roles.py``)? ``owned_rows``, ``owns`` for one,
  and ``own_row`` by ID.
* Do they run this installation (``roles.py``)? ``site_admin``, and ``administers`` before a
  write.

``tests/permissioning/test_rights_of_lists.py`` compares lists and checks for every model.
``may`` is ``can`` for what somebody attempts: it leaves a record of a refusal.

Who may change a row is said once for each model, as a ``Rule`` (``rules.py``): ``where`` is the
query, and ``allows`` the check of one row. Ask the functions above and not the rule itself. It
says nothing about READ or a wall around the row.
"""

from django.db.models import QuerySet

from opencontractserver.shared import refusals
from opencontractserver.shared.db_utils import MALFORMED_KEY
from opencontractserver.types.enums import PermissionTypes

from .actions import VERBS

NO_ROW = object()


# Whoever turns somebody away says so with one of the next three. Lookups and gates do it by
# themselves (``lookups.py``, ``one_of``, ``may`` and ``roles.py``). They are for a service
# that decides with a query of its own. No answer waits for them, and none gives away
# whether a row exists: the audit trail finds that out later (``shared/refusals.py``).


def refused(user, subject, action, *, pk=NO_ROW, among=None, in_any_case=False):
    """A check said no to ``action``. ``explain_access`` tells the reason.

    ``subject`` is the row. It is the model for what concerns none of its rows, such as
    creating one, and together with ``pk`` for a row that was not found among those that
    ``user`` may change. ``user`` may be an ID.

    The audit trail leaves out a ``pk`` without a row, and one that is not ``among`` the
    rows that somebody could change this way. ``in_any_case`` is for a person who may
    change none of them. Then a missing row leaves an entry without an object.
    """
    user_id = getattr(user, "pk", user)
    if pk is not NO_ROW:
        key = refusals.as_key(subject, pk)
        if key is not None:
            refusals.write_line(user_id, getattr(action, "value", action), subject, key)
            refusals.record_attempt(
                user_id,
                subject,
                key,
                codename(subject, action),
                among=among,
                in_any_case=in_any_case,
            )
            return
        if not in_any_case:
            return
    model, pk = (
        (subject, None) if isinstance(subject, type) else (type(subject), subject.pk)
    )
    refusals.write_line(user_id, getattr(action, "value", action), model, pk)
    if action != PermissionTypes.READ:
        refusals.record(user_id, model, pk, codename(model, action))
    elif pk is not None:
        refusals.not_found(user_id, model, pk, codename(model, action))


def not_found(user, sought, *pks):
    """``user`` asked for something and could not read it, or there is no such thing.

    ``sought`` is the model of the rows with these ``pks``, or a query for all rows that a
    name such as an address can mean, whoever may read them. It does no harm to say this
    of a row that ``user`` can read, where the answer does not tell, such as an empty list
    of the messages in a thread.
    """
    user_id = getattr(user, "pk", user)
    if isinstance(sought, QuerySet):
        read = codename(sought.model, PermissionTypes.READ)
        refusals.none_of(user_id, sought, read)
        return
    for pk in pks:
        refusals.not_found(user_id, sought, pk, codename(sought, PermissionTypes.READ))


def opened(user, model, *pks):
    """``user`` asked for these rows by their ID or address, and could read them.

    Whoever calls ``not_found`` says this otherwise. The lookups of ``BaseService`` do it by
    themselves. It counts for documents and corpuses only (``shared/openings.py``).
    """
    for pk in pks:
        if pk is not None:
            refusals.opened(getattr(user, "pk", user), model, pk)


def went_without(user, model, pks, action=PermissionTypes.READ, *, among=None):
    """A write did not find these rows among those it can use, because of READ.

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
    ``among`` is for ``refused``.
    """
    try:
        row = rows.filter(pk=pk).first()
    except MALFORMED_KEY:
        row = None
    else:
        if row is None:
            refused(user, rows.model, action, pk=pk, among=among)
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
    """The gate: whether ``user`` may do this to ``row``.

    Leaves a record of a refusal, as lookups do. ``attempt=False`` only asks, for instance
    to show or hide a button. Services say ``BaseService.require_permission`` and
    ``BaseService.user_has`` for the two.
    """
    # Every model with a rule has this on its manager, and some not on the row.
    allowed = type(row)._default_manager.user_can(user, row, action)
    if attempt and not allowed:
        refused(user, row, action)
    return allowed
