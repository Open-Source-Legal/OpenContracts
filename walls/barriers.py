"""Evaluating ethical walls.

Everything here answers one question: *is this user walled off from this
object for this permission?*  The answer is computed in SQL so that the same
rule drives single-object checks and queryset filtering.

Typical use::

    from walls import barriers

    visible = barriers.exclude_walled(Matter.objects.all(), request.user)
    if barriers.is_walled(request.user, matter, "matters.view_matter"):
        raise PermissionDenied

Walls are already applied by ``ObjectPermissionChecker``, the authentication
backend, ``get_objects_for_user`` and everything built on them; reach for
this module when a project composes its own permission queries.

Cascades
--------
Protecting a parent can protect its children. Declare the link once::

    barriers.register_cascade(Document, Matter, via="matter")

After that a wall around a ``Matter`` also walls off its ``Document`` rows.
``via`` is either an ORM lookup from the child to the parent's primary key,
or a callable that receives a subquery of walled parent keys and returns a
``Q`` on the child.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db import connections, models
from django.db.models import (
    BigIntegerField,
    BooleanField,
    Case,
    CharField,
    Exists,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.functions import Cast, Replace

from walls import registry
from walls.conf import settings as walls_settings
from walls.ctypes import get_content_type
from walls.exceptions import WallViolation

Via = str | Callable[[Any], Q]

_cascades: dict[type[models.Model], list[tuple[type[models.Model], Via]]] = {}


# ------------------------------------------------------------------ cascades
def register_cascade(
    child: type[models.Model], parent: type[models.Model], via: Via
) -> None:
    """Make walls around ``parent`` objects cover their ``child`` objects."""
    links = _cascades.setdefault(child, [])
    links[:] = [(model, link) for model, link in links if model is not parent]
    links.append((parent, via))


def unregister_cascade(
    child: type[models.Model], parent: type[models.Model] | None = None
) -> None:
    if parent is None:
        _cascades.pop(child, None)
        return
    links = _cascades.get(child, [])
    links[:] = [(model, link) for model, link in links if model is not parent]


def cascades_for(model: type[models.Model]) -> list[tuple[type[models.Model], Via]]:
    return list(
        _cascades.get(model) or _cascades.get(model._meta.concrete_model or model, [])
    )


# ------------------------------------------------------------------- helpers
def _codename(perm: Any) -> str | None:
    if perm is None:
        return None
    codename = getattr(perm, "codename", perm)
    return codename.split(".", 1)[1] if "." in codename else codename


def _identity(user: Any) -> Any:
    """Map Django's ``AnonymousUser`` to the anonymous user row, if there is one."""
    if isinstance(user, AnonymousUser) and walls_settings.ANONYMOUS_USER_NAME:
        from walls.utils import get_anonymous_user

        try:
            return get_anonymous_user()
        except Exception:  # no such row: the visitor simply has no identity
            return user
    return user


def enforced_for(user: Any) -> bool:
    """Whether walls apply to ``user`` at all."""
    if not walls_settings.ENFORCE_WALLS:
        return False
    if getattr(user, "is_superuser", False) and walls_settings.SUPERUSER_BYPASSES_WALLS:
        return False
    return True


_INTEGER_KEY = r"^-?[0-9]{1,18}$"
_UUID_KEY = r"^[0-9a-fA-F]{8}-?([0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12}$"


def _pk_values(rows: QuerySet, model: type[models.Model], ctype: Any) -> QuerySet:
    """``object_pk`` strings of ``rows`` converted to ``model``'s key type.

    Generic tables hold keys of every model in one text column, and a
    database is free to evaluate a cast before the content-type filter, so a
    bare ``CAST(object_pk AS bigint)`` can fail on another model's UUID. The
    cast is therefore wrapped in ``CASE WHEN <right content type and
    well-formed key>``. Converting this side (rather than casting the outer
    primary key to text, as django-guardian does) keeps the outer query on
    its primary-key index.
    """
    pk: Any = model._meta.pk
    while isinstance(pk, models.ForeignKey):  # multi-table inheritance
        pk = pk.target_field

    def guarded(pattern: str, value: Any, output_field: Any) -> QuerySet:
        return rows.annotate(
            _pk=Case(
                When(content_type=ctype, object_pk__regex=pattern, then=value),
                output_field=output_field,
            )
        ).values("_pk")

    if isinstance(pk, models.IntegerField):
        return guarded(
            _INTEGER_KEY, Cast("object_pk", BigIntegerField()), BigIntegerField()
        )
    if isinstance(pk, models.UUIDField):
        if connections[rows.db].features.has_native_uuid_field:
            return guarded(
                _UUID_KEY, Cast("object_pk", models.UUIDField()), models.UUIDField()
            )
        return rows.annotate(
            _pk=Replace("object_pk", Value("-"), Value(""), output_field=CharField())
        ).values("_pk")
    return rows.values("object_pk")


# --------------------------------------------------------------------- walls
def applicable_walls(user: Any, at: Any = None) -> QuerySet:
    """Walls in force that stand in ``user``'s way.

    A screen applies to the parties listed on it; a restricted wall applies
    to everybody who is *not* listed. Group parties cover their members.
    """
    from walls.models import Wall, WallParty

    user = _identity(user)
    walls = Wall.objects.in_force(at)
    user_pk = getattr(user, "pk", None)
    if user_pk is None:
        # No identity: on no screen, outside every restricted wall.
        return walls.filter(kind=Wall.Kind.INCLUDE)
    listed = Q(user_id=user_pk)
    groups = getattr(user, "groups", None)
    if groups is not None:
        listed |= Q(group_id__in=groups.values("pk"))
    membership = Exists(WallParty.objects.filter(listed, wall_id=OuterRef("pk")))
    return walls.filter(
        (Q(kind=Wall.Kind.EXCLUDE) & membership)
        | (Q(kind=Wall.Kind.INCLUDE) & ~membership)
    )


def _in_scope(
    walls: QuerySet, model: type[models.Model], codename: str | None
) -> QuerySet:
    """Keep walls that block ``codename`` on ``model``.

    A wall without listed permissions blocks everything. ``codename=None``
    asks for those walls only.
    """
    from walls.models import Wall

    scope = Wall.permissions.through.objects.filter(wall_id=OuterRef("pk"))
    unscoped = ~Exists(scope)
    if codename is None:
        return walls.filter(unscoped)
    permission_id = registry.permission_id(get_content_type(model), codename)
    if permission_id is None:
        return walls.filter(unscoped)
    return walls.filter(unscoped | Exists(scope.filter(permission_id=permission_id)))


def _reach_q(
    walls: QuerySet,
    model: type[models.Model],
    seen: tuple[type[models.Model], ...] = (),
) -> Q:
    """``Q`` on ``model`` matching rows that sit behind any of ``walls``."""
    from walls.models import WallObject

    ctype = get_content_type(model)
    protected = WallObject.objects.filter(wall__in=walls, content_type=ctype)
    q = Q(pk__in=_pk_values(protected, model, ctype))
    for parent, via in cascades_for(model):
        if parent in seen or parent is model:
            continue  # a cycle would never terminate
        parent_q = _reach_q(walls, parent, (*seen, model))
        parent_pks = parent._base_manager.filter(parent_q).values("pk")
        q |= via(parent_pks) if callable(via) else Q(**{f"{via}__in": parent_pks})
    return q


def blocked_q(user: Any, model: type[models.Model], perm: Any = None) -> Q:
    """``Q`` matching the rows of ``model`` that ``user`` is walled off from.

    ``perm`` is a codename (``"view_matter"`` or ``"matters.view_matter"``)
    or a ``Permission``. With ``perm=None`` only walls that block every
    permission count.
    """
    if not enforced_for(user):
        return Q(pk__in=[])
    walls = _in_scope(applicable_walls(user), model, _codename(perm))
    return _reach_q(walls, model)


def exclude_walled(queryset: QuerySet, user: Any, perm: Any = None) -> QuerySet:
    """Drop rows ``user`` is walled off from. No query is executed."""
    if not enforced_for(user):
        return queryset
    return queryset.filter(~blocked_q(user, queryset.model, perm))


def walled_flags(
    user: Any, model: type[models.Model], pks: Iterable[Any], codenames: list[str]
) -> QuerySet:
    """Rows of ``(pk, walled?, walled?, ...)``, one flag per codename.

    A single query answers "which of these permissions do walls take away"
    for any number of objects of one model.
    """
    walls = applicable_walls(user)
    flags = {
        f"_walled_{index}": Case(
            When(_reach_q(_in_scope(walls, model, codename), model), then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
        for index, codename in enumerate(codenames)
    }
    return (
        model._base_manager.filter(pk__in=list(pks))
        .annotate(**flags)
        .values_list("pk", *flags)
    )


def blocked_codenames(
    user: Any, obj: models.Model, codenames: Iterable[str]
) -> set[str]:
    """The subset of ``codenames`` that walls take away from ``user`` on ``obj``.

    One query, whatever the number of codenames.
    """
    codenames = list(dict.fromkeys(codenames))
    if not codenames or obj.pk is None or not enforced_for(user):
        return set()
    row = walled_flags(user, type(obj), [obj.pk], codenames).first()
    if row is None:
        return set()
    return {codename for codename, walled in zip(codenames, row[1:]) if walled}


def is_walled(user: Any, obj: models.Model, perm: Any = None) -> bool:
    """True when a wall stands between ``user`` and ``obj`` for ``perm``."""
    if obj.pk is None or not enforced_for(user):
        return False
    model = type(obj)
    return (
        model._base_manager.filter(pk=obj.pk)
        .filter(blocked_q(user, model, perm))
        .exists()
    )


def require_unwalled(user: Any, obj: models.Model, perm: Any = None) -> None:
    """Raise :class:`~walls.exceptions.WallViolation` if ``user`` is walled off."""
    if is_walled(user, obj, perm):
        raise WallViolation(
            "An ethical wall prevents this user from accessing the object."
        )


def walls_between(user: Any, obj: models.Model, perm: Any = None) -> list:
    """The walls that keep ``user`` away from ``obj``. For explanations and
    admin screens; costs one query per candidate wall."""
    if obj.pk is None or not enforced_for(user):
        return []
    from walls.models import Wall

    model = type(obj)
    candidates = _in_scope(applicable_walls(user), model, _codename(perm))
    target = model._base_manager.filter(pk=obj.pk)
    return [
        wall
        for wall in candidates
        if target.filter(_reach_q(Wall.objects.filter(pk=wall.pk), model)).exists()
    ]


class WallRing:
    """The walls around one object, loaded once and evaluated in memory.

    Use it to answer the question for many users at a time ("who can still
    see this matter?"). For one user prefer :func:`is_walled`.
    """

    def __init__(self, obj: models.Model, at: Any = None) -> None:
        self.obj = obj
        self.walls: list[Any] = []
        self._users: dict[Any, set[Any]] = {}
        self._groups: dict[Any, set[Any]] = {}
        self._scopes: dict[Any, set[str]] = {}
        if obj.pk is None or not walls_settings.ENFORCE_WALLS:
            return
        self.walls = self._reaching(obj, at)
        if not self.walls:
            return
        from walls.models import Wall, WallParty

        ids = [wall.pk for wall in self.walls]
        for wall_id, user_id, group_id in WallParty.objects.filter(
            wall_id__in=ids
        ).values_list("wall_id", "user_id", "group_id"):
            if user_id is not None:
                self._users.setdefault(wall_id, set()).add(user_id)
            else:
                self._groups.setdefault(wall_id, set()).add(group_id)
        ctype_id = get_content_type(obj).pk
        for wall_id, scoped_ctype, codename in Wall.permissions.through.objects.filter(
            wall_id__in=ids
        ).values_list("wall_id", "permission__content_type_id", "permission__codename"):
            scope = self._scopes.setdefault(wall_id, set())
            if scoped_ctype == ctype_id:
                scope.add(codename)

    @staticmethod
    def _reaching(obj: models.Model, at: Any) -> list[Any]:
        from walls.models import Wall

        model = type(obj)
        ctypes = [get_content_type(model)]
        pending = [model]
        seen = {model}
        while pending:
            for parent, _ in cascades_for(pending.pop()):
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
                    ctypes.append(get_content_type(parent))
        candidates = (
            Wall.objects.in_force(at)
            .filter(protected_objects__content_type__in=ctypes)
            .distinct()
        )
        target = model._base_manager.filter(pk=obj.pk)
        return [
            wall
            for wall in candidates
            if target.filter(_reach_q(Wall.objects.filter(pk=wall.pk), model)).exists()
        ]

    def __bool__(self) -> bool:
        return bool(self.walls)

    def _covers(self, wall: Any, codename: str | None) -> bool:
        scope = self._scopes.get(wall.pk)
        if scope is None:
            return True  # blocks every permission
        return codename is not None and codename in scope

    def _stops(self, wall: Any, user_id: Any, group_ids: Iterable[Any]) -> bool:
        listed = user_id in self._users.get(wall.pk, ()) or bool(
            self._groups.get(wall.pk, set()).intersection(group_ids)
        )
        return listed if wall.kind == wall.Kind.EXCLUDE else not listed

    def blocks(
        self, user: Any, group_ids: Iterable[Any], codename: str | None = None
    ) -> bool:
        """Whether a wall keeps ``user`` (member of ``group_ids``) from ``codename``."""
        if not self.walls or not enforced_for(user):
            return False
        group_ids = set(group_ids)
        return any(
            self._covers(wall, codename) and self._stops(wall, user.pk, group_ids)
            for wall in self.walls
        )

    def filter_codenames(
        self, user: Any, group_ids: Iterable[Any], codenames: Iterable[str]
    ) -> set[str]:
        """``codenames`` minus those the walls take away from ``user``."""
        group_ids = set(group_ids)
        return {
            codename
            for codename in codenames
            if not self.blocks(user, group_ids, codename)
        }

    def walled_users_q(self, codename: str | None = None) -> Q:
        """``Q`` on the user model matching users kept away from the object."""
        from walls.utils import group_member_ids

        walled = Q(pk__in=[])
        for wall in self.walls:
            if not self._covers(wall, codename):
                continue
            listed = Q(pk__in=list(self._users.get(wall.pk, ())))
            groups = self._groups.get(wall.pk)
            if groups:
                listed |= Q(pk__in=group_member_ids(list(groups)))
            walled |= listed if wall.kind == wall.Kind.EXCLUDE else ~listed
        if walls_settings.SUPERUSER_BYPASSES_WALLS:
            walled &= Q(is_superuser=False)
        return walled


def explain(user: Any, obj: models.Model, perm: str) -> dict[str, Any]:
    """Why ``user`` can or cannot use ``perm`` on ``obj``.

    Returns ``{"allowed", "granted", "sources", "walled", "walls"}`` where
    ``sources`` lists how the permission is granted (``"superuser"``,
    ``"user"``, ``"group:<name>"``) and ``walls`` lists the walls in the way.
    """
    from walls.core import ObjectPermissionChecker
    from walls.utils import get_group_obj_perms_model

    codename = _codename(perm) or ""
    checker = ObjectPermissionChecker(user)
    subject = checker.user
    sources: list[str] = []
    if subject is not None and subject.is_active:
        if subject.is_superuser:
            sources.append("superuser")
        if codename in set(checker.get_user_perms(obj)):
            sources.append("user")
        group_model = get_group_obj_perms_model(obj)
        rows = group_model.objects.filter(
            group__in=subject.groups.all(),
            permission__codename=codename,
            **group_model.objects._object_filter(obj),
        )
        if group_model.objects.is_generic():
            rows = rows.filter(content_type=get_content_type(obj))
        sources.extend(
            f"group:{name}" for name in rows.values_list("group__name", flat=True)
        )
    walls = walls_between(user, obj, codename)
    return {
        "allowed": bool(sources) and not walls,
        "granted": bool(sources),
        "sources": sources,
        "walled": bool(walls),
        "walls": walls,
    }


# ---------------------------------------------------------------- creation
def _build(
    kind: str, name: str, parties: Any, objects: Any, permissions: Any, **fields: Any
) -> Any:
    from django.db import transaction

    from walls import audit
    from walls.models import Wall
    from walls.shortcuts import resolve_permissions

    fields.setdefault("created_by", audit.current_actor())
    with transaction.atomic():
        wall = Wall.objects.create(name=name, kind=kind, **fields)
        if permissions:
            wall.permissions.set(resolve_permissions(permissions))
        if parties:
            wall.add_parties(*parties)
        if objects:
            wall.protect(*objects)
    return wall


def screen(
    name: str,
    parties: Iterable[Any] = (),
    objects: Iterable[Any] = (),
    permissions: Iterable[Any] = (),
    **fields: Any,
) -> Any:
    """Create a screen: ``parties`` are kept out of ``objects``."""
    from walls.models import Wall

    return _build(Wall.Kind.EXCLUDE, name, parties, objects, permissions, **fields)


def restrict(
    name: str,
    parties: Iterable[Any] = (),
    objects: Iterable[Any] = (),
    permissions: Iterable[Any] = (),
    **fields: Any,
) -> Any:
    """Create a restricted wall: only ``parties`` may reach ``objects``."""
    from walls.models import Wall

    return _build(Wall.Kind.INCLUDE, name, parties, objects, permissions, **fields)


def hold(
    name: str, objects: Iterable[Any], permissions: Iterable[Any], **fields: Any
) -> Any:
    """Create a legal hold: nobody may use ``permissions`` on ``objects``.

    ``permissions`` must be given (typically the change and delete
    permissions); a hold that blocked everything would hide the objects.
    """
    permissions = list(permissions)
    if not permissions:
        raise ValueError("A legal hold needs the permissions it freezes.")
    return restrict(name, (), objects, permissions, **fields)
