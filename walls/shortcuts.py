"""Convenience functions. Signatures match ``guardian.shortcuts``.

Additions over django-guardian: :func:`assign_perms`, :func:`remove_perms`
and :func:`set_perms` (several permissions in one statement), and the
``respect_walls`` argument of :func:`get_users_with_perms`.
"""

from __future__ import annotations

import warnings
from collections import defaultdict
from collections.abc import Iterable
from functools import lru_cache
from typing import Any, TypeVar

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db.models import Model, Q, QuerySet
from django.shortcuts import _get_queryset  # type: ignore[attr-defined]

from walls import barriers, registry
from walls.core import ObjectPermissionChecker
from walls.ctypes import get_content_type
from walls.exceptions import (
    MixedContentTypeError,
    MultipleIdentityAndObjectError,
    WrongAppError,
)
from walls.utils import (
    get_anonymous_user,
    get_group_model,
    get_group_obj_perms_model,
    get_identity,
    get_user_obj_perms_model,
    group_member_ids,
    group_memberships,
)

T = TypeVar("T", bound=Model)


# ---------------------------------------------------------------- helpers
@lru_cache(None)
def _get_ct_cached(app_label: str, codename: str) -> ContentType:
    return ContentType.objects.get(app_label=app_label, permission__codename=codename)


def clear_ct_cache(**kwargs: Any) -> None:
    _get_ct_cached.cache_clear()


def _global_permission(perm: Permission | str) -> Permission:
    if isinstance(perm, Permission):
        return perm
    try:
        app_label, codename = perm.split(".", 1)
    except ValueError:
        raise ValueError(
            "For global permissions, first argument must be in format: "
            f"'app_label.codename' (is {perm!r})"
        )
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def _strip_app_label(perm: Permission | str) -> Permission | str:
    if isinstance(perm, str) and "." in perm:
        return perm.split(".", 1)[1]
    return perm


def resolve_permissions(perms: Iterable[Permission | str]) -> list[Permission]:
    """Turn ``"app_label.codename"`` strings into ``Permission`` rows."""
    return [_global_permission(perm) for perm in perms]


def _is_bulk(value: Any) -> bool:
    return isinstance(value, (QuerySet, list))


def _manager(user: Any, obj: Any) -> Any:
    """Object-permission manager for the identity kind and target."""
    target = obj.model if isinstance(obj, QuerySet) else obj
    if isinstance(target, list):
        target = target[0]
    model = (
        get_user_obj_perms_model(target)
        if user is not None
        else get_group_obj_perms_model(target)
    )
    return model.objects


# ------------------------------------------------------------------ write
def assign_perm(perm: str | Permission, user_or_group: Any, obj: Any = None) -> Any:
    """Grant ``perm`` to a user or group, globally or on ``obj``.

    ``user_or_group`` and ``obj`` may each be a list or queryset for bulk
    grants, but not both at once. Without ``obj`` the permission is added to
    the user's / group's model-level permissions and ``perm`` must be
    ``"app_label.codename"``.
    """
    if isinstance(user_or_group, list) and not user_or_group:
        return None
    if isinstance(obj, list) and not obj:
        return None
    user, group = get_identity(user_or_group)
    if obj is None:
        permission = _global_permission(perm)
        if user is not None:
            user.user_permissions.add(permission)
        elif group is not None:
            group.permissions.add(permission)
        return permission

    perm = _strip_app_label(perm)
    identity = user if user is not None else group
    manager = _manager(user, obj)
    if _is_bulk(obj):
        if _is_bulk(user_or_group):
            raise MultipleIdentityAndObjectError(
                "Only bulk operations on either users/groups OR objects supported"
            )
        return manager.bulk_assign_perm(perm, identity, obj)
    if _is_bulk(user_or_group):
        return manager.assign_perm_to_many(perm, identity, obj, ignore_conflicts=True)
    return manager.assign_perm(perm, identity, obj)


def assign(perm: Any, user_or_group: Any, obj: Any = None) -> Any:
    warnings.warn(
        "Shortcut function 'assign' is being renamed to 'assign_perm'. "
        "Update your code accordingly.",
        DeprecationWarning,
        stacklevel=2,
    )
    return assign_perm(perm, user_or_group, obj)


def remove_perm(
    perm: str | Permission, user_or_group: Any = None, obj: Any = None
) -> tuple[int, dict] | None:
    """Revoke ``perm`` from a user or group, globally or on ``obj``."""
    if isinstance(user_or_group, list) and not user_or_group:
        return None
    if obj is None and _is_bulk(user_or_group):
        raise MultipleIdentityAndObjectError(
            "Bulk global permissions removal is not supported"
        )
    user, group = get_identity(user_or_group)
    if obj is None:
        permission = _global_permission(perm)
        if user is not None:
            user.user_permissions.remove(permission)
        elif group is not None:
            group.permissions.remove(permission)
        return None

    perm = _strip_app_label(perm)
    if isinstance(obj, list) and not obj:
        return None
    identity = user if user is not None else group
    manager = _manager(user, obj)
    if _is_bulk(obj):
        if _is_bulk(user_or_group):
            raise MultipleIdentityAndObjectError(
                "Only bulk operations on either users/groups OR objects are supported"
            )
        return manager.bulk_remove_perm(perm, identity, obj)
    if _is_bulk(user_or_group):
        return manager.remove_perm_from_many(perm, identity, obj)
    return manager.remove_perm(perm, identity, obj)


def assign_perms(
    perms: Iterable[str | Permission], user_or_group: Any, obj: Model
) -> list:
    """Grant several permissions on one object in a single statement."""
    user, group = get_identity(user_or_group)
    return _manager(user, obj).assign_perms(
        [_strip_app_label(perm) for perm in perms], user or group, obj
    )


def remove_perms(
    perms: Iterable[str | Permission], user_or_group: Any, obj: Model
) -> tuple[int, dict]:
    """Revoke several permissions on one object in a single statement."""
    user, group = get_identity(user_or_group)
    return _manager(user, obj).remove_perms(
        [_strip_app_label(perm) for perm in perms], user or group, obj
    )


def set_perms(
    perms: Iterable[str | Permission], user_or_group: Any, obj: Model
) -> None:
    """Make ``perms`` the complete set ``user_or_group`` holds on ``obj``."""
    user, group = get_identity(user_or_group)
    _manager(user, obj).set_perms(
        [_strip_app_label(perm) for perm in perms], user or group, obj
    )


# ------------------------------------------------------------------- read
def get_perms(user_or_group: Any, obj: Model) -> list[str]:
    """Codenames ``user_or_group`` effectively holds on ``obj``."""
    return ObjectPermissionChecker(user_or_group).get_perms(obj)


def get_user_perms(user: Any, obj: Model) -> QuerySet:
    """Codenames granted to ``user`` directly on ``obj`` (no groups)."""
    return ObjectPermissionChecker(user).get_user_perms(obj)


def get_group_perms(user_or_group: Any, obj: Model) -> QuerySet:
    """Codenames granted on ``obj`` through groups."""
    return ObjectPermissionChecker(user_or_group).get_group_perms(obj)


def get_perms_for_model(cls: type[Model] | Model | str) -> QuerySet:
    """Every ``Permission`` defined for a model (class, instance or label)."""
    if isinstance(cls, str):
        app_label, model_name = cls.split(".")
        model: Any = apps.get_model(app_label, model_name)
    else:
        model = cls
    return Permission.objects.filter(content_type=get_content_type(model))


def _obj_rows(perm_model: Any, ctype: Any, obj: Model) -> QuerySet:
    """All grants stored on ``obj`` in ``perm_model``."""
    if perm_model.objects.is_generic():
        return perm_model.objects.filter(content_type=ctype, object_pk=str(obj.pk))
    return perm_model.objects.filter(content_object_id=obj.pk)


def _only_perms(
    rows: QuerySet, ctype: Any, only_with_perms_in: Iterable[str] | None
) -> QuerySet:
    if only_with_perms_in is None:
        return rows
    ids = list(registry.permission_ids(ctype, only_with_perms_in).values())
    return rows.filter(permission_id__in=ids)


def get_users_with_perms(
    obj: Model,
    attach_perms: bool = False,
    with_superusers: bool = False,
    with_group_users: bool = True,
    only_with_perms_in: list[str] | None = None,
    respect_walls: bool = True,
) -> Any:
    """Users holding permissions on ``obj``.

    Returns a queryset, or with ``attach_perms=True`` a ``{user: [codenames]}``
    dict built with a fixed number of queries.

    Users that an ethical wall keeps away from ``obj`` are left out unless
    ``respect_walls=False`` (use that to list the stored grants themselves).
    """
    ctype = get_content_type(obj)
    all_user_rows = _obj_rows(get_user_obj_perms_model(obj), ctype, obj)
    all_group_rows = _obj_rows(get_group_obj_perms_model(obj), ctype, obj)
    # ``only_with_perms_in`` narrows who is returned, not what is attached.
    user_rows = _only_perms(all_user_rows, ctype, only_with_perms_in)
    group_rows = _only_perms(all_group_rows, ctype, only_with_perms_in)
    # A single IN over a UNION ALL lets the database start from the grants.
    holder_ids = user_rows.values("user_id")
    if with_group_users:
        holder_ids = holder_ids.union(
            group_member_ids(group_rows.values("group_id")), all=True
        )
    holders = Q(pk__in=holder_ids)
    if with_superusers:
        holders |= Q(is_superuser=True)
    users = get_user_model().objects.filter(holders)

    ring = barriers.WallRing(obj) if respect_walls else None
    if not attach_perms:
        if ring:
            users = users.exclude(ring.walled_users_q())
        return users

    people = list(users)
    direct: dict[Any, set[str]] = defaultdict(set)
    for user_id, codename in all_user_rows.filter(user__in=people).values_list(
        "user_id", "permission__codename"
    ):
        direct[user_id].add(codename)

    effective = with_group_users or with_superusers
    via_group: dict[Any, set[str]] = defaultdict(set)
    memberships: dict[Any, set[Any]] = defaultdict(set)
    if people and (effective or ring):
        memberships = group_memberships(user.pk for user in people)
    if effective and people:
        by_group: dict[Any, set[str]] = defaultdict(set)
        for group_id, codename in all_group_rows.values_list(
            "group_id", "permission__codename"
        ):
            by_group[group_id].add(codename)
        for user_id, group_ids in memberships.items():
            for group_id in group_ids:
                via_group[user_id] |= by_group.get(group_id, set())

    everything: list[str] | None = None
    result: dict[Any, list[str]] = {}
    for user in people:
        if not user.is_active:
            perms: set[str] = set()
        elif not effective:
            perms = set(direct[user.pk])
        elif user.is_superuser:
            if everything is None:
                everything = list(
                    get_perms_for_model(obj).values_list("codename", flat=True)
                )
            perms = set(everything)
        else:
            perms = direct[user.pk] | via_group[user.pk]
        if ring:
            perms = ring.filter_codenames(user, memberships[user.pk], perms)
            if not perms:
                continue
        result[user] = sorted(perms)
    return result


def get_groups_with_perms(
    obj: Model, attach_perms: bool = False, only_with_perms_in: list[str] | None = None
) -> Any:
    """Groups holding permissions on ``obj``.

    Returns a queryset, or with ``attach_perms=True`` a ``{group: [codenames]}``
    dict built with a single query.
    """
    ctype = get_content_type(obj)
    all_rows = _obj_rows(get_group_obj_perms_model(obj), ctype, obj)
    # ``only_with_perms_in`` narrows which groups are returned, not what is attached.
    rows = _only_perms(all_rows, ctype, only_with_perms_in)
    if not attach_perms:
        return get_group_model().objects.filter(pk__in=rows.values("group_id"))
    if only_with_perms_in is not None:
        all_rows = all_rows.filter(group_id__in=rows.values("group_id"))
    mapping: dict[Any, list[str]] = defaultdict(list)
    for row in all_rows.select_related("group", "permission").order_by("pk"):
        mapping[row.group].append(row.permission.codename)
    return dict(mapping)


# ------------------------------------------------------ objects for a user
def _compute_codenames_and_ctype(
    perms: str | Iterable[str],
) -> tuple[ContentType | None, set[str]]:
    if isinstance(perms, str):
        perms = [perms]
    ctype = None
    app_label = None
    codenames = set()
    for perm in perms:
        if "." in perm:
            new_app_label, codename = perm.split(".", 1)
            if app_label is not None and app_label != new_app_label:
                raise MixedContentTypeError(
                    "Given perms must have same app label "
                    f"({app_label} != {new_app_label})"
                )
            app_label = new_app_label
        else:
            codename = perm
        codenames.add(codename)
        if app_label is not None:
            new_ctype = _get_ct_cached(app_label, codename)
            if ctype is not None and ctype != new_ctype:
                raise MixedContentTypeError(
                    f"ContentType was once computed to be {ctype} and another one {new_ctype}"
                )
            ctype = new_ctype
    return ctype, codenames


def _compute_queryset(ctype: Any, klass: Any) -> tuple[Any, QuerySet]:
    if ctype is None and klass is not None:
        queryset = _get_queryset(klass)
        ctype = get_content_type(queryset.model)
    elif ctype is not None and klass is None:
        queryset = _get_queryset(ctype.model_class())
    elif klass is None:
        raise WrongAppError("Cannot determine content type")
    else:
        queryset = _get_queryset(klass)
        if ctype != get_content_type(queryset.model):
            raise MixedContentTypeError(
                "Content type for given perms and klass differs"
            )
    return ctype, queryset


def _granted_pks(
    perm_model: Any, ctype: Any, target: type[Model], **filters: Any
) -> QuerySet:
    """Keys of ``target`` rows granted by ``perm_model`` rows matching ``filters``.

    The keys come back in the target's own key type, so the outer
    ``pk IN (...)`` can use the primary-key index.
    """
    if perm_model.objects.is_generic():
        rows = perm_model.objects.filter(content_type=ctype, **filters)
        return barriers._pk_values(rows, target, ctype)
    return perm_model.objects.filter(**filters).values("content_object_id")


def _granted_q(
    target: type[Model],
    ctype: Any,
    permission_ids: list[int] | None,
    user: Any = None,
    group: Any = None,
    use_groups: bool = True,
) -> Q:
    """Rows of ``target`` on which the identity holds one of ``permission_ids``.

    ``permission_ids=None`` means "any permission at all".
    """
    scope: dict[str, Any] = {}
    if permission_ids is not None:
        if not permission_ids:
            return Q(pk__in=[])
        scope = (
            {"permission_id": permission_ids[0]}
            if len(permission_ids) == 1
            else {"permission_id__in": permission_ids}
        )
    if user is None:
        return Q(
            pk__in=_granted_pks(
                get_group_obj_perms_model(target), ctype, target, group=group, **scope
            )
        )
    keys = _granted_pks(
        get_user_obj_perms_model(target), ctype, target, user=user, **scope
    )
    if use_groups:
        # One IN over a UNION ALL, not an OR of two INs: the database can then
        # start from the (few) grants and reach the rows through the primary
        # key, instead of testing every row of the table against both sets.
        keys = keys.union(
            _granted_pks(
                get_group_obj_perms_model(target),
                ctype,
                target,
                group_id__in=user.groups.values("pk"),
                **scope,
            ),
            all=True,
        )
    return Q(pk__in=keys)


def get_objects_for_user(
    user: Any,
    perms: str | list[str],
    klass: Any = None,
    use_groups: bool = True,
    any_perm: bool = False,
    with_superuser: bool = True,
    accept_global_perms: bool = True,
) -> Any:
    """Objects on which ``user`` holds ``perms``.

    The whole rule is evaluated by the database - grants are never loaded
    into Python - and rows behind an ethical wall are removed.

    Parameters:
        user: a user or ``AnonymousUser``.
        perms: one codename or a list; all must be of one model. Use
            ``"app_label.codename"`` unless ``klass`` is given.
        klass: a model, manager or queryset to start from.
        use_groups: count grants received through groups.
        any_perm: one of ``perms`` is enough (default: all are required).
        with_superuser: a superuser gets everything.
        accept_global_perms: a model-level permission counts for every object.
    """
    ctype, codenames = _compute_codenames_and_ctype(perms)
    ctype, queryset = _compute_queryset(ctype, klass)
    target = queryset.model
    walled_for = user
    ordered = sorted(codenames)

    def unwalled(rows: QuerySet, names: Iterable[str]) -> QuerySet:
        """Apply walls to rows the user fully qualifies for."""
        if not barriers.enforced_for(walled_for):
            return rows
        names = list(names) or [None]  # type: ignore[list-item]
        blocked = [barriers.blocked_q(walled_for, target, name) for name in names]
        if any_perm:
            # Qualifying through any one permission that is not walled off.
            open_ = Q()
            for q in blocked:
                open_ |= ~q
            return rows.filter(open_)
        for q in blocked:
            rows = rows.filter(~q)
        return rows

    if with_superuser and user.is_superuser:
        return unwalled(queryset, ordered)
    if user.is_anonymous:
        user = get_anonymous_user()

    global_perms: set[str] = set()
    if accept_global_perms and with_superuser:
        global_perms = {
            code for code in ordered if user.has_perm(f"{ctype.app_label}.{code}")
        }
        if global_perms and (any_perm or global_perms == codenames):
            return unwalled(queryset, ordered if not any_perm else sorted(global_perms))

    needed = [code for code in ordered if code not in global_perms]
    ids = registry.permission_ids(ctype, needed)
    enforced = barriers.enforced_for(walled_for)

    if not needed:
        # perms=[]: every object the user holds any grant on.
        allowed = _granted_q(target, ctype, None, user=user, use_groups=use_groups)
        return unwalled(queryset.filter(allowed), [])

    if any_perm:
        if not enforced:
            allowed = _granted_q(
                target,
                ctype,
                [ids[code] for code in needed if code in ids],
                user=user,
                use_groups=use_groups,
            )
            return queryset.filter(allowed)
        allowed = Q(pk__in=[])
        for code in needed:
            granted = _granted_q(
                target,
                ctype,
                [ids[code]] if code in ids else [],
                user=user,
                use_groups=use_groups,
            )
            allowed |= granted & ~barriers.blocked_q(walled_for, target, code)
        return queryset.filter(allowed)

    for code in needed:
        queryset = queryset.filter(
            _granted_q(
                target,
                ctype,
                [ids[code]] if code in ids else [],
                user=user,
                use_groups=use_groups,
            )
        )
    return unwalled(queryset, ordered)


def get_objects_for_group(
    group: Any,
    perms: str | list[str],
    klass: Any = None,
    any_perm: bool = False,
    accept_global_perms: bool = True,
) -> Any:
    """Objects on which ``group`` holds ``perms``. Walls do not apply to groups."""
    ctype, codenames = _compute_codenames_and_ctype(perms)
    ctype, queryset = _compute_queryset(ctype, klass)
    target = queryset.model
    ordered = sorted(codenames)

    global_perms: set[str] = set()
    if accept_global_perms:
        global_perms = set(
            group.permissions.filter(
                content_type=ctype, codename__in=ordered
            ).values_list("codename", flat=True)
        )
        if global_perms and (any_perm or global_perms == codenames):
            return queryset

    needed = [code for code in ordered if code not in global_perms]
    ids = registry.permission_ids(ctype, needed)
    if not needed:
        return queryset.filter(_granted_q(target, ctype, None, group=group))
    if any_perm:
        return queryset.filter(
            _granted_q(target, ctype, [ids[c] for c in needed if c in ids], group=group)
        )
    for code in needed:
        queryset = queryset.filter(
            _granted_q(target, ctype, [ids[code]] if code in ids else [], group=group)
        )
    return queryset
