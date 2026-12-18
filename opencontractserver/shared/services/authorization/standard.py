"""Default object access. The public flag contributes READ only."""

from django.apps import apps
from django.db.models import Q

from opencontractserver.shared.permission_cache import (
    MISS,
    cached_user_can,
    store_user_can,
)
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import PermissionTypes as P

from .actions import allows, from_codenames


def grant_ids(model, user, *, groups=False, any_action=False):
    """Lazy direct or group READ grant IDs, including models without grant tables."""
    name = model._meta.model_name
    kind = "group" if groups else "user"
    try:
        table = apps.get_model(model._meta.app_label, f"{name}{kind}objectpermission")
    except LookupError:
        return []
    actor = (
        {"group_id__in": user.groups.values("pk")} if groups else {"user_id": user.pk}
    )
    if not any_action:
        actor["permission__codename"] = f"read_{name}"
    return table.objects.filter(**actor).values("content_object_id")


def readable(model, user, *, include_groups=True):
    """Compose this predicate on the object's own queryset, including in EXISTS."""
    public = Q(is_public=True)
    if user is None or user.is_anonymous:
        return public
    allowed = public | Q(creator_id=user.pk) | Q(pk__in=grant_ids(model, user))
    if include_groups:
        allowed |= Q(pk__in=grant_ids(model, user, groups=True))
    return allowed


def can_access(
    user_val, instance, permission, *, include_group_permissions=True, request=None
):
    """Evaluate a loaded object without losing the query-free creator and public paths."""
    from opencontractserver.utils.permissioning import get_users_permissions_for_obj

    user = resolve_user_for_user_can(user_val)
    if user is None:
        return False
    public = getattr(instance, "is_public", False)
    if permission == P.READ and public:
        return True
    if not getattr(user, "is_authenticated", False):
        return False
    if user.id is not None and getattr(instance, "creator_id", None) == user.id:
        return True

    meta = instance._meta
    key = (
        user.id,
        meta.app_label,
        meta.model_name,
        instance.pk,
        permission.value,
        include_group_permissions,
    )
    cached = cached_user_can(*key)
    if cached is not MISS:
        return cached
    if request is None:
        collect = get_users_permissions_for_obj
    else:
        from opencontractserver.utils.permission_optimizer import get_request_optimizer

        collect = get_request_optimizer(request).get_granted
    names = collect(user, instance, include_group_permissions=include_group_permissions)
    granted = from_codenames(names, meta.model_name)
    if public:
        granted.add(P.READ)
    result = allows(granted, permission)
    store_user_can(*key, result)
    return result


def is_published(instance):
    """Legacy publication is a grant to the configured default group."""
    from django.conf import settings
    from guardian.shortcuts import get_groups_with_perms

    groups = get_groups_with_perms(instance, attach_perms=False)
    return groups.filter(name=settings.DEFAULT_PERMISSIONS_GROUP).count() == 1
