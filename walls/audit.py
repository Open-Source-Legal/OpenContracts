"""Audit trail for access-control changes.

Two switches control what is written to :class:`walls.models.AuditEvent`:

``WALLS_AUDIT_WALLS`` (default ``True``)
    every change to a wall, its parties and its protected objects.
``WALLS_AUDIT_GRANTS`` (default ``False``)
    every object-permission grant and revocation made through Walls.

The *actor* is whoever is responsible for the change. Set it for a block of
code with :func:`actor`, or for every request by installing
``walls.middleware.AuditActorMiddleware``::

    from walls import audit

    with audit.actor(request.user):
        wall.add_parties(lateral_hire)
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from walls.conf import settings as walls_settings

_actor: ContextVar[Any] = ContextVar("walls_audit_actor", default=None)


@contextmanager
def actor(user: Any) -> Iterator[None]:
    """Attribute every change made inside the block to ``user``."""
    token = _actor.set(user)
    try:
        yield
    finally:
        _actor.reset(token)


def set_actor(user: Any) -> Any:
    """Low-level setter for middleware; returns a token for :func:`reset_actor`."""
    return _actor.set(user)


def reset_actor(token: Any) -> None:
    _actor.reset(token)


def current_actor() -> Any:
    """The acting user, or ``None`` when unknown or not a saved user."""
    user = _actor.get()
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user if getattr(user, "pk", None) is not None else None


def grants_enabled() -> bool:
    return bool(walls_settings.AUDIT_GRANTS)


def walls_enabled() -> bool:
    return bool(walls_settings.AUDIT_WALLS)


def _text(value: Any) -> str:
    return str(value)[:255] if value is not None else ""


def _base() -> dict[str, Any]:
    who = current_actor()
    return {"actor": who, "actor_repr": _text(who)}


def _principal(field: str, principal: Any) -> dict[str, Any]:
    if principal is None:
        return {}
    return {field: principal, "principal_repr": _text(principal)}


def _write(events: list[Any]) -> None:
    if events:
        from walls.models import AuditEvent

        AuditEvent.objects.bulk_create(events)


def _record_permission_events(
    action: str,
    field: str,
    principals: Iterable[Any],
    codenames: Iterable[str],
    ctype: Any,
    object_pks: Iterable[Any],
) -> None:
    from walls.models import AuditEvent

    base = _base()
    codenames = list(codenames)
    object_pks = [str(pk) for pk in object_pks]
    _write(
        [
            AuditEvent(
                action=action,
                content_type_id=ctype.pk,
                object_pk=object_pk,
                permission=codename,
                **_principal(field, principal),
                **base,
            )
            for principal in principals
            for object_pk in object_pks
            for codename in codenames
        ]
    )


def record_grants(
    field: str,
    principals: Iterable[Any],
    codenames: Iterable[str],
    ctype: Any,
    object_pks: Iterable[Any],
) -> None:
    if grants_enabled():
        _record_permission_events(
            "grant", field, principals, codenames, ctype, object_pks
        )


def record_revocations(
    field: str,
    principals: Iterable[Any],
    codenames: Iterable[str],
    ctype: Any,
    object_pks: Iterable[Any],
) -> None:
    if grants_enabled():
        _record_permission_events(
            "revoke", field, principals, codenames, ctype, object_pks
        )


# ------------------------------------------------------------------- walls
def _wall(wall: Any) -> dict[str, Any]:
    return {"wall_id": wall.pk, "wall_name": _text(wall.name)}


def record_wall(wall: Any, action: str, detail: dict[str, Any] | None = None) -> None:
    if not walls_enabled():
        return
    from walls.models import AuditEvent

    fields = _wall(wall)
    if action == AuditEvent.Action.WALL_DELETED:
        fields["wall_id"] = None  # the row is going away
    _write([AuditEvent(action=action, detail=detail or {}, **fields, **_base())])


def record_wall_parties(
    wall: Any, parties: Iterable[Any], *, added: bool, link: bool = True
) -> None:
    """Record parties joining or leaving a wall.

    ``link=False`` stores the principal by name and id only. It is used when
    the event is written from a ``post_delete`` signal, where the user or
    group may itself be on its way out and a foreign key to it would dangle.
    """
    if not walls_enabled():
        return
    from walls.models import AuditEvent

    action = AuditEvent.Action.PARTY_ADDED if added else AuditEvent.Action.PARTY_REMOVED
    base = {**_wall(wall), **_base()}
    _write(
        [
            AuditEvent(action=action, **_party_fields(party, wall.kind, link), **base)
            for party in parties
        ]
    )


def _party_fields(party: Any, kind: str, link: bool) -> dict[str, Any]:
    from django.core.exceptions import ObjectDoesNotExist

    field = "user" if party.user_id is not None else "group"
    pk = getattr(party, f"{field}_id")
    try:
        principal = getattr(party, field)
    except ObjectDoesNotExist:
        return {
            "principal_repr": f"{field} #{pk} (deleted)",
            "detail": {"kind": kind, f"{field}_id": pk},
        }
    if link:
        return {"detail": {"kind": kind}, **_principal(field, principal)}
    return {
        "principal_repr": _text(principal),
        "detail": {"kind": kind, f"{field}_id": pk},
    }


def record_wall_objects(
    wall: Any, rows: Iterable[Any], *, added: bool, link: bool = True
) -> None:
    """Record objects going behind, or coming out from behind, a wall."""
    if not walls_enabled():
        return
    from walls.models import AuditEvent

    action = (
        AuditEvent.Action.OBJECT_PROTECTED
        if added
        else AuditEvent.Action.OBJECT_RELEASED
    )
    base = {**_wall(wall), **_base()}
    _write(
        [
            AuditEvent(
                action=action,
                content_type_id=row.content_type_id if link else None,
                object_pk=str(row.object_pk),
                detail={"kind": wall.kind, "content_type_id": row.content_type_id},
                **base,
            )
            for row in rows
        ]
    )
