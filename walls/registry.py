"""Process-level lookup caches.

django-guardian resolves the ``Permission`` row and the object-permission
model again on every single call.  Both are effectively static for the life
of a process, so Walls remembers them:

* ``(content type, codename) -> permission id``
* ``target model -> its direct (or generic) object-permission model``

The caches are dropped on ``post_migrate`` and whenever a ``Permission`` or
``ContentType`` row is saved or deleted through the ORM (see
``walls.apps.WallsConfig.ready``).  Only hits are stored, never misses, so a
permission created by another process is picked up on first use.
"""

from __future__ import annotations

from collections.abc import Iterable
from threading import RLock
from typing import Any

from django.contrib.auth.models import Permission
from django.db.models import Model

_lock = RLock()
_permission_ids: dict[tuple[Any, str], int] = {}
_perms_models: dict[tuple[Any, ...], list[type[Model]]] = {}
_direct_models: dict[tuple[Any, ...], list[type[Model]]] = {}


def clear(**kwargs: Any) -> None:
    """Forget everything. Safe to connect directly to a signal."""
    with _lock:
        _permission_ids.clear()
        _perms_models.clear()
        _direct_models.clear()


def permission_ids(ctype: Any, codenames: Iterable[str]) -> dict[str, int]:
    """Map each known codename of ``ctype`` to its permission id.

    Unknown codenames are simply absent from the result. At most one query
    is issued, and only when a codename is not cached yet.
    """
    wanted = list(dict.fromkeys(codenames))
    found: dict[str, int] = {}
    missing: list[str] = []
    for codename in wanted:
        pk = _permission_ids.get((ctype.pk, codename))
        if pk is None:
            missing.append(codename)
        else:
            found[codename] = pk
    if missing:
        # A model has a handful of permissions: load them all in one go so
        # the next codename of the same model is already known.
        rows = (
            Permission.objects.filter(content_type_id=ctype.pk)
            .order_by()
            .values_list("codename", "pk")
        )
        with _lock:
            for codename, pk in rows:
                _permission_ids[(ctype.pk, codename)] = pk
                if codename in missing:
                    found[codename] = pk
    return found


def permission_id(ctype: Any, codename: str) -> int | None:
    """Permission id for ``codename`` on ``ctype``; ``None`` if there is none."""
    pk = _permission_ids.get((ctype.pk, codename))
    if pk is not None:
        return pk
    return permission_ids(ctype, [codename]).get(codename)


def remember_permission(permission: Permission) -> None:
    with _lock:
        _permission_ids[(permission.content_type_id, permission.codename)] = (
            permission.pk
        )


def cached_models(
    cache: dict[tuple[Any, ...], list[type[Model]]], key: tuple[Any, ...], build: Any
) -> list[type[Model]]:
    try:
        return cache[key]
    except KeyError:
        value = build()
        with _lock:
            cache[key] = value
        return value
