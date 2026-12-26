"""Default object access. The public flag contributes READ only.

Ethical walls, when enforced, override every rule in this module.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

from django.apps import apps
from django.db.models import Q, QuerySet

from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .actions import VERBS, allows, from_codenames
from .labels import is_shown_by_public_corpus, shown_by_public_corpus

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from django.db.models import Model

    from opencontractserver.users.models import User as UserModel


logger = logging.getLogger(__name__)


def grant_table(model, *, groups=False):
    """The model that stores grants on ``model``. Some models have none."""
    name = model._meta.model_name
    if name is None:
        raise RuntimeError(f"Concrete manager invoked on abstract model {model}")
    kind = "group" if groups else "user"
    try:
        return apps.get_model(model._meta.app_label, f"{name}{kind}objectpermission")
    except (LookupError, ImportError):
        return None


def grant_ids(model, user, *, groups=False, action=P.READ):
    """Lazy direct or group grant IDs. An explicit None selects grants of any kind."""
    table = grant_table(model, groups=groups)
    if table is None:
        return []
    actor = (
        {"group_id__in": user.groups.values("pk")} if groups else {"user_id": user.pk}
    )
    if action is not None:
        actor["permission__codename"] = f"{VERBS[action]}_{model._meta.model_name}"
    return table.objects.filter(**actor).values("content_object_id")


def shared_beyond(row, user_id) -> bool:
    """Whether anyone but ``user_id`` holds a grant on ``row``, of any kind."""
    people = grant_table(type(row)).objects.filter(content_object=row)
    groups = grant_table(type(row), groups=True).objects.filter(content_object=row)
    return people.exclude(user_id=user_id).exists() or groups.exists()


def _without_grants(user, action):
    public = Q(is_public=True) if action == P.READ else Q(pk__in=[])
    return (
        public | Q(creator_id=user.pk)
        if getattr(user, "is_authenticated", False)
        else public
    )


def authorized(model, user, action, *, include_groups=True):
    """Match creator or explicit grants for one action. Only READ can be public.

    Nobody changes what they cannot read, so any other action takes READ as well.
    A public corpus also shows its label set (see ``labels``).
    An ethical wall overrides all of them (see ``ethical_walls.fence``).
    """
    allowed = _own_rights(model, user, action, include_groups)
    if action != P.READ:
        allowed &= _own_rights(model, user, P.READ, include_groups)
    return allowed & ethical_walls.fence(model, user, action)


def _own_rights(model, user, action, include_groups):
    """What ``authorized`` says about one action, before walls."""
    allowed = _without_grants(user, action)
    if user is not None and not user.is_anonymous:
        allowed |= Q(pk__in=grant_ids(model, user, action=action))
        if include_groups:
            allowed |= Q(pk__in=grant_ids(model, user, groups=True, action=action))
    if action == P.READ:
        shown = shown_by_public_corpus(model, user)
        if shown is not None:
            allowed |= shown
    return allowed


def readable_tree(model, user):
    """Only the legacy tree directory tolerates unexpected grant lookup failures."""
    try:
        return readable(model, user)
    except Exception:
        logger.exception("Could not resolve tree grants for %s", model._meta.label)
        return _without_grants(user, P.READ) & ethical_walls.fence(model, user)


def readable(model, user, *, include_groups=True):
    return authorized(model, user, P.READ, include_groups=include_groups)


def authorized_rows(model, user, action, *, include_groups=True):
    """Rows of ``model`` that allow ``action``, in no order. Usually a subquery."""
    allowed = authorized(model, user, action, include_groups=include_groups)
    return without_tree_walk(model.objects.filter(allowed))


def readable_rows(model, user, *, include_groups=True):
    return authorized_rows(model, user, P.READ, include_groups=include_groups)


def can_access(
    user_val: int | str | UserModel | AnonymousUser | None,
    instance: Model,
    permission: P,
    *,
    include_group_permissions: bool = True,
    request: Any = None,
) -> bool:
    """Evaluate a loaded object without losing the query-free creator and public paths."""
    from opencontractserver.utils.permissioning import get_users_permissions_for_obj

    user = resolve_user_for_user_can(user_val)
    if user is None:
        return False
    # A wall beats the public flag, authorship and every grant.
    if ethical_walls.walled(user, instance, permission, request=request):
        return False
    public = getattr(instance, "is_public", False)
    if permission == P.READ and public:
        return True
    signed_in = getattr(user, "is_authenticated", False)
    if (
        signed_in
        and user.id is not None
        and getattr(instance, "creator_id", None) == user.id
    ):
        return True
    if permission == P.READ and is_shown_by_public_corpus(user, instance):
        return True
    if not signed_in:
        return False

    if request is None:
        names = get_users_permissions_for_obj(
            user, instance, include_group_permissions=include_group_permissions
        )
    else:
        from opencontractserver.utils.permission_optimizer import get_request_optimizer

        names = get_request_optimizer(request).get_granted(
            user, instance, include_group_permissions=include_group_permissions
        )
    granted = from_codenames(names, instance._meta.model_name)
    readable = public or P.READ in granted
    if permission == P.READ or not allows(granted | {P.READ}, permission):
        return permission == P.READ and readable
    return readable or is_shown_by_public_corpus(user, instance)


def is_locked_by_other(user, instance):
    """A row someone else is working on cannot be edited or deleted."""
    holder_id = getattr(instance, "user_lock_id", None)
    return holder_id is not None and holder_id != getattr(user, "id", None)


def is_published(instance):
    """Legacy publication is a grant to the configured default group."""
    from django.conf import settings
    from walls.shortcuts import get_groups_with_perms

    from .policies import POLICIES

    policy = POLICIES.get(instance._meta.label_lower)
    if policy is not None and not policy.grants:
        return False

    # Walls returns a queryset when attach_perms is false.
    groups = cast(QuerySet, get_groups_with_perms(instance, attach_perms=False))
    return groups.filter(name=settings.DEFAULT_PERMISSIONS_GROUP).count() == 1
