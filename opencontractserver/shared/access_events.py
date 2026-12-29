"""Changes of access that are neither a grant nor a wall, for the audit trail.

The Walls library records grants and walls as ``walls.AuditEvent``. More things decide who
can open or do what: the public flag, which groups a person is in, the role and state of
an account, who moderates a corpus, and the keys that let a program in. They are recorded
next to the others, with the same author (``audit_actor``) and in the transaction of the
change.

A bare ``QuerySet.update`` leaves no entry. For the public flag there is ``set_public``.
Nor does a membership or an appointment that goes because the person, the group or the
corpus is deleted.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models import Model, QuerySet
from walls import audit
from walls.ctypes import get_content_type
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import (
    ACCOUNT_CHANGED,
    CREDENTIAL_CHANGED,
    MADE_PRIVATE,
    MADE_PUBLIC,
    MODERATOR_REMOVED,
    MODERATOR_SET,
)
from opencontractserver.shared.audit_actor import naming_the_actor

_LONGEST = AuditEvent._meta.get_field("principal_repr").max_length


def _name(who: Any) -> str:
    """It stays readable when the account or the group is gone."""
    return "" if who is None else str(who)[:_LONGEST]


def _record(events: Iterable[dict[str, Any]], leaving: Collection[Any] = ()) -> None:
    """``leaving`` are the IDs of accounts that are being deleted. An entry about that
    keeps their name, and cannot point at them."""
    with naming_the_actor():
        actor = audit.current_actor()
        author = None if getattr(actor, "pk", None) in leaving else actor
        AuditEvent.objects.bulk_create(
            AuditEvent(actor=author, actor_repr=_name(actor), **event)
            for event in events
        )


def _about(row: Model) -> dict[str, Any]:
    return {"content_type": get_content_type(row), "object_pk": str(row.pk)}


def record_publication(row: Model) -> None:
    """Everyone may read ``row`` from now on, or not any more, as its flag says."""
    action = MADE_PUBLIC if getattr(row, "is_public") else MADE_PRIVATE
    _record([{"action": action, **_about(row)}])


def set_public(rows: QuerySet, is_public: bool) -> None:
    """``rows.update(is_public=…)``, with an entry for each row that this changes."""
    with transaction.atomic():
        every = rows.model._base_manager
        changed = every.filter(
            pk__in=rows.order_by().values("pk"), is_public=not is_public
        )
        # Locked, so that two that publish the same row at once leave one entry.
        locked = changed.select_for_update().order_by("pk")
        pks = list(locked.values_list("pk", flat=True))
        if not pks:
            return
        every.filter(pk__in=pks).update(is_public=is_public)
        _record(
            {
                "action": MADE_PUBLIC if is_public else MADE_PRIVATE,
                "content_type": get_content_type(rows.model),
                "object_pk": str(pk),
            }
            for pk in pks
        )


def record_moderator(
    appointment: Any, *, removed: bool = False, leaving: Collection[Any] = ()
) -> None:
    """Who moderates a corpus, and with which powers. ``leaving`` as in ``_record``."""
    _record(
        [
            {
                "action": MODERATOR_REMOVED if removed else MODERATOR_SET,
                "user": appointment.user,
                "principal_repr": _name(appointment.user),
                "detail": {} if removed else {"powers": appointment.permissions},
                **_about(appointment.corpus),
            }
        ],
        leaving,
    )


def record_credential(row: Model, holder: Any, **detail: Any) -> None:
    """A key lets a program in as ``holder``. ``detail`` says what happened to it and what
    it opens, and never holds the key."""
    _record(
        [
            {
                "action": CREDENTIAL_CHANGED,
                "user": holder,
                "principal_repr": _name(holder),
                "detail": detail,
                **_about(row),
            }
        ]
    )


def record_membership(
    action: str, user_ids: Collection[Any], group_ids: Collection[Any]
) -> None:
    """Each of these people joined or left each of these groups."""
    people = get_user_model()._base_manager.in_bulk(user_ids)
    groups = Group.objects.in_bulk(group_ids)
    _record(
        {
            "action": action,
            "user": person,
            "group": group,
            "principal_repr": _name(person),
            "detail": {"group": group.name},
        }
        for person in people.values()
        for group in groups.values()
    )


def record_account_change(account: Any, changed: dict[str, bool]) -> None:
    """``changed`` has the new value of each flag, such as ``is_superuser``."""
    _record(
        [
            {
                "action": ACCOUNT_CHANGED,
                "user": account,
                "principal_repr": _name(account),
                "detail": changed,
            }
        ]
    )
