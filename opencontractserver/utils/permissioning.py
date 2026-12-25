from __future__ import annotations

import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any, TypeVar

import django
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import transaction  # noqa: F401 - preserve the existing module alias
from walls import audit
from walls.ctypes import get_content_type
from walls.shortcuts import assign_perms, remove_perms
from walls.utils import get_identity

from opencontractserver.shared.audit_actor import naming_the_actor
from opencontractserver.shared.grant_cache import (  # noqa: F401 - legacy import alias
    PermissionGrantCache as _InstancePermsCache,
)
from opencontractserver.shared.grant_cache import (
    cached_permission_grants,
    permission_grant_change,
)
from opencontractserver.shared.prefetch_attrs import (
    permission_prefetch,
)
from opencontractserver.shared.request_memo import forget_memos
from opencontractserver.shared.services.authorization.actions import (
    VERBS,
    expand_grants,
)
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.users.models import User as UserModel

User = get_user_model()
logger = logging.getLogger(__name__)

# Generic bound to ``django.db.models.Model`` so ``get_for_user_or_none`` returns
# the concrete model type back to callers (e.g. ``Extract | None`` rather than
# the abstract ``Model | None``). Without this, mypy can't see ``.name`` /
# ``.fieldset`` etc. on the helper's return value.
_T_Model = TypeVar("_T_Model", bound=django.db.models.Model)


def set_permissions_for_obj_to_user(
    user_val: int | str | UserModel | AnonymousUser,
    instance: django.db.models.Model,
    permissions: list[PermissionTypes],
    *,
    is_new: bool = False,
    request: Any = None,
) -> None:
    """
    Given an instance of a django Model, a user id or instance, and a list of desired permissions,
    **REPLACE** current permissions with specified permissions. Pass empty list to permissions to completely
    de-provision a user's permissions.

    Public READ, creator access and grants through groups are independent. Nothing is
    written for a model whose rule reads no grants (``policies.takes_grants``), such as
    an annotation or a label.

    Args:
        is_new: The object was just created, so there are no grants to lock and
            read. Saves two queries.
        request: Also invalidate entries on the supplied request. Shared revisions
            expire other held instance/request snapshots for this object and user
            in this process, even without a request. Both tiers discard reads
            from rolled-back transactions and savepoints.

    Django membership/model-permission edits and Walls admin forms share
    this cache lifetime. Raw Walls or through-table writes, caller-supplied
    prefetch attributes, and creator/public fields retain explicit invalidation
    duties: ``grant_cache.permission_grant_change``, or load the row again.
    """

    from opencontractserver.shared.services.authorization.policies import takes_grants

    if not takes_grants(type(instance)):
        return

    # Provides some flexibility to use ids where passing object is not practical
    if isinstance(user_val, str) or isinstance(user_val, int):
        user = User.objects.get(id=user_val)
    else:
        account, group = get_identity(user_val)  # A visitor is "Anonymous".
        if account is None:
            raise TypeError(f"{group!r} is a group. This writes grants of people.")
        user = account

    model_name = instance._meta.model_name
    requested = expand_grants(permissions)
    codenames = {action: f"{verb}_{model_name}" for action, verb in VERBS.items()}
    wanted = {name for action, name in codenames.items() if action in requested}
    with permission_grant_change(instance, user.id, request=request):
        held: set[str] = set()
        if not is_new:
            # Serialize replacements on the one row guaranteed to exist even
            # when the user has no grants. Otherwise two of them can each miss
            # the other's uncommitted inserts and leave their union.
            # NO KEY UPDATE still allows unrelated foreign-key references.
            (
                type(instance)
                ._base_manager.using(instance._state.db)
                .select_for_update(no_key=True)
                .values_list("pk", flat=True)
                .get(pk=instance.pk)
            )
            held = set(
                getattr(instance, f"{model_name}userobjectpermission_set")
                .filter(user_id=user.id, permission__codename__in=codenames.values())
                .values_list("permission__codename", flat=True)
            )
        # Only the difference: every write is an entry in the audit trail.
        if held - wanted:
            remove_perms(sorted(held - wanted), user, instance)
        if wanted - held:
            assign_perms(sorted(wanted - held), user, instance)


def copy_grants(source: django.db.models.Model, target: django.db.models.Model) -> None:
    """Give a new ``target`` every user and group grant that ``source`` has."""
    for holder in ("user", "group"):
        accessor = f"{source._meta.model_name}{holder}objectpermission_set"
        grants = getattr(target, accessor)
        copies = []
        rights: defaultdict[Any, list[str]] = defaultdict(list)
        held = getattr(source, accessor).select_related(holder, "permission")
        for grant in held.order_by("permission_id"):
            who, permission = getattr(grant, holder), grant.permission
            copies.append(
                grants.model(
                    content_object=target, permission=permission, **{holder: who}
                )
            )
            rights[who].append(permission.codename)
        # The audit trail takes one INSERT for all who hold the same rights.
        alike: defaultdict[tuple[str, ...], list[Any]] = defaultdict(list)
        for who, codenames in rights.items():
            alike[tuple(codenames)].append(who)
        with naming_the_actor():
            grants.bulk_create(copies)
            for names, holders in alike.items():
                kind = get_content_type(target)
                audit.record_grants(holder, holders, names, kind, [target.pk])
    forget_memos()


def _granted_codenames(
    user: UserModel | AnonymousUser, instance: Any, include_groups: bool
) -> set[str]:
    """The grants ``user`` holds on ``instance``, from its prefetch or in one query."""
    name = instance._meta.model_name
    own = permission_prefetch(instance, user.id)
    by_group = permission_prefetch(instance, user.id, groups=True)
    if own is not None and (by_group is not None or not include_groups):
        rows = [*own, *by_group] if include_groups else own
        return {row.permission.codename for row in rows}

    held = getattr(instance, f"{name}userobjectpermission_set").filter(user_id=user.id)
    codenames = held.values_list("permission__codename", flat=True)
    if include_groups:
        by_group = getattr(instance, f"{name}groupobjectpermission_set").filter(
            group_id__in=user.groups.values("pk")
        )
        codenames = codenames.union(
            by_group.values_list("permission__codename", flat=True)
        )
    return set(codenames)


@cached_permission_grants
def get_users_permissions_for_obj(
    user: UserModel | AnonymousUser,
    instance: django.db.models.Model,
    include_group_permissions: bool = True,
) -> set[str]:
    """
    The permission codenames ``user`` has on ``instance``, READ included when the
    row is public. Superusers get no more than anyone else.

    Remembered on the instance for its lifetime. ``set_permissions_for_obj_to_user``
    drops the entry; ``refresh_from_db`` does not (``INSTANCE_PERMS_CACHE_ATTR``).
    """
    name = instance._meta.model_name
    public = {f"read_{name}"} if getattr(instance, "is_public", False) else set()
    if hasattr(instance, f"{name}userobjectpermission_set"):
        return public | _granted_codenames(user, instance, include_group_permissions)
    # A model without grant tables, such as AnnotationLabel: its creator may do all.
    # A visitor has no id, and some models have no creator.
    if user.id is not None and getattr(instance, "creator_id", None) == user.id:
        return {f"{verb}_{name}" for verb in ("create", "read", "update", "remove")}
    return public


def get_for_user_or_none(
    model_cls: type[_T_Model],
    pk: Any,
    user: UserModel | AnonymousUser | None,
) -> _T_Model | None:
    """Compatibility entry point for callers using the model's default manager."""
    from opencontractserver.shared.services.authorization import lookup

    return lookup(model_cls._default_manager, pk, user)
