"""Signal receivers that keep the audit trail of wall changes.

Changes made with ``bulk_create`` or ``QuerySet.update`` send no signals;
``Wall.add_parties`` and ``Wall.protect`` record their own events.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from django.db.models.signals import m2m_changed, post_delete, post_save

from walls import audit

# Walls being deleted right now: their parties and protected objects go with
# them and are summarised by the single "wall deleted" event.
_deleting: ContextVar[frozenset] = ContextVar("walls_deleting", default=frozenset())


@contextmanager
def deleting(*wall_ids: Any) -> Iterator[None]:
    """Mark walls as being deleted for the duration of the block."""
    token = _deleting.set(_deleting.get() | frozenset(wall_ids))
    try:
        yield
    finally:
        _deleting.reset(token)


# Set while ``Wall.remove_parties`` / ``Wall.unprotect`` delete rows: they
# write their own, fully linked events.
_recorded_by_caller: ContextVar[bool] = ContextVar("walls_recorded", default=False)


@contextmanager
def recorded_by_caller() -> Iterator[None]:
    token = _recorded_by_caller.set(True)
    try:
        yield
    finally:
        _recorded_by_caller.reset(token)


def _snapshot(wall: Any) -> dict[str, Any]:
    return {
        "kind": wall.kind,
        "is_active": wall.is_active,
        "reference": wall.reference,
        "starts_at": wall.starts_at.isoformat() if wall.starts_at else None,
        "expires_at": wall.expires_at.isoformat() if wall.expires_at else None,
    }


def wall_saved(sender: Any, instance: Any, created: bool, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    action = (
        AuditEvent.Action.WALL_CREATED if created else AuditEvent.Action.WALL_UPDATED
    )
    audit.record_wall(instance, action, _snapshot(instance))


def wall_deleted(sender: Any, instance: Any, **kwargs: Any) -> None:
    from walls.models import AuditEvent

    # Events written while the wall was being torn down must not keep
    # pointing at it; their ``wall_name`` still identifies it.
    AuditEvent.objects.filter(wall_id=instance.pk).update(wall=None)
    audit.record_wall(instance, AuditEvent.Action.WALL_DELETED, _snapshot(instance))


def wall_permissions_changed(
    sender: Any, instance: Any, action: str, pk_set: Any, **kwargs: Any
) -> None:
    from django.contrib.auth.models import Permission

    from walls.models import AuditEvent

    if action not in ("post_add", "post_remove", "post_clear"):
        return
    codenames = sorted(
        Permission.objects.filter(pk__in=pk_set or ()).values_list(
            "codename", flat=True
        )
    )
    audit.record_wall(
        instance,
        AuditEvent.Action.WALL_UPDATED,
        {"permissions": action.removeprefix("post_"), "codenames": codenames},
    )


def _surviving_wall(instance: Any) -> Any:
    """The wall a deleted child belonged to, unless it is going away too."""
    from walls.models import Wall

    if _recorded_by_caller.get() or instance.wall_id in _deleting.get():
        return None
    return Wall.objects.filter(pk=instance.wall_id).first()


def party_saved(sender: Any, instance: Any, created: bool, **kwargs: Any) -> None:
    if created:
        audit.record_wall_parties(instance.wall, [instance], added=True)


def party_deleted(sender: Any, instance: Any, **kwargs: Any) -> None:
    wall = _surviving_wall(instance)
    if wall is not None:
        # The user or group may be the thing being deleted: do not link to it.
        audit.record_wall_parties(wall, [instance], added=False, link=False)


def object_saved(sender: Any, instance: Any, created: bool, **kwargs: Any) -> None:
    if created:
        audit.record_wall_objects(instance.wall, [instance], added=True)


def object_deleted(sender: Any, instance: Any, **kwargs: Any) -> None:
    wall = _surviving_wall(instance)
    if wall is not None:
        audit.record_wall_objects(wall, [instance], added=False, link=False)


def connect() -> None:
    from walls.models import Wall, WallObject, WallParty

    post_save.connect(wall_saved, sender=Wall, dispatch_uid="walls.wall_saved")
    post_delete.connect(wall_deleted, sender=Wall, dispatch_uid="walls.wall_deleted")
    m2m_changed.connect(
        wall_permissions_changed,
        sender=Wall.permissions.through,
        dispatch_uid="walls.wall_permissions_changed",
    )
    post_save.connect(party_saved, sender=WallParty, dispatch_uid="walls.party_saved")
    post_delete.connect(
        party_deleted, sender=WallParty, dispatch_uid="walls.party_deleted"
    )
    post_save.connect(
        object_saved, sender=WallObject, dispatch_uid="walls.object_saved"
    )
    post_delete.connect(
        object_deleted, sender=WallObject, dispatch_uid="walls.object_deleted"
    )
