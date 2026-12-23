from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, TypeVar

import django
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import transaction  # noqa: F401 - preserve the existing module alias
from walls.shortcuts import assign_perms, remove_perm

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
from opencontractserver.shared.services.authorization.actions import (
    VERBS,
    expand_grants,
)
from opencontractserver.shared.services.authorization.standard import can_access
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


def _default_user_can(
    user_val: int | str | UserModel | AnonymousUser | None,
    instance: django.db.models.Model,
    permission: PermissionTypes,
    *,
    include_group_permissions: bool = True,
    request: Any = None,
) -> bool:
    """Compatibility entry point for UserCanMixin."""
    return can_access(
        user_val,
        instance,
        permission,
        include_group_permissions=include_group_permissions,
        request=request,
    )


def set_permissions_for_obj_to_user(
    user_val: int | str | UserModel,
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

    Public READ, creator access and grants through groups are independent.

    Args:
        is_new: When True, skip the upfront ``remove_perm`` sweep — safe and
            correct on freshly-created objects (no prior permissions to clear).
            Saves 7 DB ops per call and leaves a single INSERT. The default
            of False preserves the full
            replace semantics for sharing flows / permission downgrades that
            depend on prior perms being cleared (e.g. CRUD → READ-only).
            Ingest paths (``import_annotations``, ``corpus.add_document``,
            label-creation, etc.) should pass ``is_new=True``.
        request: Also invalidate entries on the supplied request. Shared revisions
            expire other held instance/request snapshots for this object and user
            in this process, even without a request. Both tiers discard reads
            from rolled-back transactions and savepoints.

    Django membership/model-permission edits and Walls admin forms share
    this cache lifetime. Raw Walls or through-table writes, caller-supplied
    prefetch attributes, and creator/public fields retain explicit invalidation
    duties; see the permission guide.
    """

    # Provides some flexibility to use ids where passing object is not practical
    if isinstance(user_val, str) or isinstance(user_val, int):
        user = User.objects.get(id=user_val)
    else:
        user = user_val

    model_name = instance._meta.model_name
    app_name = instance._meta.app_label

    requested = expand_grants(permissions)
    with permission_grant_change(instance, user.id, request=request):
        # Failure to revoke any grant must abort the entire replacement.
        if not is_new:
            # Serialize replacements on the one row guaranteed to exist even
            # when the user has no grants. Otherwise concurrent sweeps can
            # each miss the other's uncommitted inserts and leave their union.
            # NO KEY UPDATE still allows unrelated foreign-key references.
            (
                type(instance)
                ._base_manager.using(instance._state.db)
                .select_for_update(no_key=True)
                .values_list("pk", flat=True)
                .get(pk=instance.pk)
            )
            for verb in VERBS.values():
                remove_perm(f"{app_name}.{verb}_{model_name}", user, instance)
        granted = [
            f"{verb}_{model_name}"
            for action, verb in VERBS.items()
            if action in requested
        ]
        if granted:
            # One INSERT for the whole set, whatever its size.
            assign_perms(granted, user, instance)


def copy_grants(source: django.db.models.Model, target: django.db.models.Model) -> None:
    """Give a new ``target`` every user and group grant that ``source`` has."""
    for holder in ("user", "group"):
        accessor = f"{source._meta.model_name}{holder}objectpermission_set"
        grants = getattr(target, accessor)
        grants.bulk_create(
            grants.model(
                content_object=target,
                permission_id=grant.permission_id,
                **{f"{holder}_id": getattr(grant, f"{holder}_id")},
            )
            for grant in getattr(source, accessor).all()
        )


def get_users_group_ids(user_instance: UserModel) -> list[str | int]:
    """
    For a given user, return list of group ids it belongs to.
    """

    return list(user_instance.groups.all().values_list("id", flat=True))


def get_permission_id_to_name_map_for_model(
    instance: django.db.models.Model,
) -> dict[int, str]:
    """
    Map each permission id defined for the instance's model to its codename,
    read straight from the database. Object-permission rows carry the
    permission id, so this turns them back into codenames.
    """

    model_name = instance._meta.model_name
    app_label = instance._meta.app_label

    model_type = ContentType.objects.get(app_label=app_label, model=model_name)
    return dict(
        Permission.objects.filter(content_type_id=model_type.id).values_list(
            "id", "codename"
        )
    )


@cached_permission_grants
def get_users_permissions_for_obj(
    user: UserModel,
    instance: django.db.models.Model,
    include_group_permissions: bool = True,
) -> set[str]:
    """Return the set of object-permission codenames the user has on
    ``instance``.

    Tier 1 of issue #1640's caching strategy: results are memoized on the
    instance under ``INSTANCE_PERMS_CACHE_ATTR``, keyed by
    ``(user_id, include_group_permissions_bool)``. Cache lifetime equals
    the instance lifetime; ``set_permissions_for_obj_to_user`` clears
    matching entries when a grant changes. ``refresh_from_db`` does NOT
    clear the cache — callers that mutate object-permission rows out-of-band and
    reuse the same Python object must drop the attribute manually.

    ``include_group_permissions`` defaults to ``True`` — same as
    :meth:`PermissionQueryOptimizer.get_granted`, :func:`_default_user_can`
    and every ``Manager.user_can`` / ``obj.user_can`` surface. One default,
    one answer: ad-hoc callers who skip the flag get group permissions
    folded in just like the rest of the authorization stack.
    """

    model_name = instance._meta.model_name
    logger.debug(
        f"get_users_permissions_for_obj() - Starting check for {user.username} with model type {model_name}"
    )

    app_label = instance._meta.app_label
    logger.debug(f"get_users_permissions_for_obj - App name: {app_label}")

    # Check if the model has Django Walls permission tables
    # Some models (like AnnotationLabel) use creator-based permissions instead.
    #
    # Tier 1 safety on this branch: ``set_permissions_for_obj_to_user`` is
    # effectively a no-op on creator-based models — its only side-effect is
    # ``assign_perm`` / ``remove_perm``, both of which mutate object-permission
    # tables that don't exist for these models. The cached value therefore
    # cannot go stale from the documented mutation path. The only ways for
    # it to drift are (a) re-parenting the instance (changing ``creator_id``)
    # or (b) toggling ``is_public`` — both rare, both already require the
    # caller to ``refresh_from_db`` and follow the same manual-``delattr``
    # contract that object-permission-backed models honour.
    if not hasattr(instance, f"{model_name}userobjectpermission_set"):
        logger.debug(
            f"Model {model_name} has no object-permission tables, using creator-based permissions"
        )
        # For models without object permissions, use creator-based permissions
        model_permissions_for_user: set[str] = set()

        # Superusers are computed like any other user (scoped admin access,
        # 2026-05) — no blanket grant. Creator / is_public rules apply to
        # admins too.
        # Creator has full CRUD permissions
        if hasattr(instance, "creator_id") and instance.creator_id == user.id:
            model_permissions_for_user = {
                f"create_{model_name}",
                f"read_{model_name}",
                f"update_{model_name}",
                f"remove_{model_name}",
            }
        # Public objects are readable by all
        elif hasattr(instance, "is_public") and instance.is_public:
            model_permissions_for_user.add(f"read_{model_name}")

        logger.debug(f"Creator-based permissions: {model_permissions_for_user}")
        return model_permissions_for_user

    # Superusers are computed like any other user on object-permission-enabled models
    # too (scoped admin access, 2026-05) — no blanket grant of the full
    # create/read/update/remove/comment/publish/permission set. Admins resolve
    # their real object-permission grants through the prefetch / object-permission path below.

    # Fast path: consume per-user object-permission prefetches if attached. Missing attr
    # (different user, or no prefetch) falls through to the object-permission path below.
    prefetched_user_perms = permission_prefetch(instance, user.id)
    if prefetched_user_perms is not None:
        model_permissions_for_user = {
            perm.permission.codename for perm in prefetched_user_perms
        }
        if hasattr(instance, "is_public") and instance.is_public:
            model_permissions_for_user.add(f"read_{model_name}")

        if include_group_permissions:
            prefetched_group_perms = permission_prefetch(instance, user.id, groups=True)
            if prefetched_group_perms is not None:
                for perm in prefetched_group_perms:
                    model_permissions_for_user.add(perm.permission.codename)
            else:
                # Partial prefetch: user perms cached but group perms not — fall back for groups only.
                permission_id_to_name_map = get_permission_id_to_name_map_for_model(
                    instance=instance
                )
                this_users_group_perms = getattr(
                    instance, f"{model_name}groupobjectpermission_set"
                ).filter(group_id__in=get_users_group_ids(user_instance=user))
                for perm in this_users_group_perms:
                    model_permissions_for_user.add(
                        permission_id_to_name_map[perm.permission_id]
                    )
        return model_permissions_for_user

    this_user_perms = getattr(instance, f"{model_name}userobjectpermission_set")

    logger.debug(f"get_users_permissions_for_obj - this_user_perms: {this_user_perms}")
    permission_id_to_name_map = get_permission_id_to_name_map_for_model(
        instance=instance
    )
    logger.debug(
        f"get_users_permissions_for_obj - permission_id_to_name_map: {permission_id_to_name_map}"
    )

    # Build list of permission names from the permission type ids
    model_permissions_for_user = {
        permission_id_to_name_map[perm.permission_id]
        for perm in this_user_perms.filter(user_id=user.id)
    }

    # Don't forget to throw a read permission on if object is public
    if hasattr(instance, "is_public") and instance.is_public:
        model_permissions_for_user.add(f"read_{model_name}")

    # If we're looking at group permissions... add those too
    if include_group_permissions:
        this_users_group_perms = getattr(
            instance, f"{model_name}groupobjectpermission_set"
        ).filter(group_id__in=get_users_group_ids(user_instance=user))
        logger.debug(
            f"get_users_permissions_for_obj - this_users_group_perms: {this_users_group_perms}"
        )
        for perm in this_users_group_perms:
            model_permissions_for_user.add(
                permission_id_to_name_map[perm.permission_id]
            )

    logger.debug(f"Final permissions: {model_permissions_for_user}")

    return model_permissions_for_user


def get_for_user_or_none(
    model_cls: type[_T_Model],
    pk: Any,
    user: UserModel | AnonymousUser | None,
) -> _T_Model | None:
    """Compatibility entry point for callers using the model's default manager."""
    from opencontractserver.shared.services.authorization import lookup

    return lookup(model_cls._default_manager, pk, user)
