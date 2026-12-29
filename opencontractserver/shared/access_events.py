"""Changes of access that are neither a grant nor a wall, for the audit trail.

The Walls library records grants and walls as ``walls.AuditEvent``. Three more things
decide who can open what: the public flag of a corpus or an analysis, which groups a
person is in, and the role and state of an account. They are recorded next to the others,
with the same author (``audit_actor``) and in the transaction of the change.

What changes rows in bulk (``QuerySet.update``) leaves no entry. Nor does a membership
that goes because the person or the group is deleted.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Model
from walls import audit
from walls.ctypes import get_content_type
from walls.models import AuditEvent

from opencontractserver.constants.permissioning import (
    ACCOUNT_CHANGED,
    MADE_PRIVATE,
    MADE_PUBLIC,
)
from opencontractserver.shared.audit_actor import naming_the_actor

_LONGEST = AuditEvent._meta.get_field("principal_repr").max_length


def _name(who: Any) -> str:
    """It stays readable when the account or the group is gone."""
    return "" if who is None else str(who)[:_LONGEST]


def _record(events: Iterable[dict[str, Any]]) -> None:
    with naming_the_actor():
        actor = audit.current_actor()
        AuditEvent.objects.bulk_create(
            AuditEvent(actor=actor, actor_repr=_name(actor), **event)
            for event in events
        )


def record_publication(row: Model) -> None:
    """Everyone may read ``row`` from now on, or not any more, as its flag says."""
    _record(
        [
            {
                "action": MADE_PUBLIC if getattr(row, "is_public") else MADE_PRIVATE,
                "content_type": get_content_type(row),
                "object_pk": str(row.pk),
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
