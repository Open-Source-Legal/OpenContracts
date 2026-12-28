from __future__ import annotations

import logging
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import django
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from walls import audit
from walls.ctypes import get_content_type
from walls.shortcuts import assign_perms, remove_perms
from walls.utils import get_identity

from opencontractserver.shared.audit_actor import naming_the_actor
from opencontractserver.shared.grant_cache import (
    permission_grant_change,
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


def set_permissions_for_obj_to_user(
    user_val: int | str | UserModel | AnonymousUser,
    instance: django.db.models.Model,
    permissions: list[PermissionTypes],
    *,
    is_new: bool = False,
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

    A request that remembers the old grants forgets them. So it does after changes of
    group membership and in the Walls admin forms. Whoever writes to the grant tables in
    another way does it in ``grant_cache.permission_grant_change``.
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
    with permission_grant_change(instance, user.id):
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
