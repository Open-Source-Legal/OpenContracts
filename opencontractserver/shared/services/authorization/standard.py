"""Default object access. The public flag contributes READ only.

A public corpus shows its label set, and the labels in it, to its readers.

Ethical walls, when enforced, override every rule in this module.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.db.models import Exists, OuterRef, Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.db_utils import without_tree_walk
from opencontractserver.shared.grant_cache import grant_table, granted_codenames
from opencontractserver.shared.user_can_mixin import (
    is_deactivated,
    resolve_user_for_user_can,
)
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .actions import VERBS, allows, from_codenames

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from django.db.models import Model

    from opencontractserver.users.models import User as UserModel


logger = logging.getLogger(__name__)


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


def shown_label_sets(user):
    """The IDs of the label sets that public corpuses show to ``user``."""
    corpuses = Corpus.objects.filter(
        ethical_walls.fence(Corpus, user),
        ethical_walls.scope_fence(user, label_set="label_set"),
        is_public=True,
        label_set__isnull=False,
    )
    return without_tree_walk(corpuses).values_list("label_set_id", flat=True)


def shown_by_public_corpus(model, user):
    """The condition for label sets or labels that are shown. None for other models."""
    if model._meta.app_label != "annotations":
        return None
    if model._meta.model_name == "labelset":
        return Exists(shown_label_sets(user).filter(label_set_id=OuterRef("pk")))
    if model._meta.model_name == "annotationlabel":
        memberships = model.included_in_labelsets.through.objects
        return Exists(
            memberships.filter(
                annotationlabel_id=OuterRef("pk"),
                labelset_id__in=shown_label_sets(user),
            )
        )
    return None


def is_shown_by_public_corpus(user, instance):
    """The same rule for one loaded row."""
    shown = shown_by_public_corpus(type(instance), user)
    if shown is None or instance.pk is None:
        return False
    return type(instance)._base_manager.filter(Q(shown), pk=instance.pk).exists()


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
    A public corpus also shows its label set (``shown_by_public_corpus``).
    An ethical wall overrides all of them (see ``ethical_walls.fence``), and a
    deactivated account has none.
    """
    if is_deactivated(user):
        return Q(pk__in=[])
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


def readable_but_for_walls(model, user):
    """For what outlives a deleted row. The walls around that row are handed down."""
    return _own_rights(model, user, P.READ, True)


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
) -> bool:
    """Evaluate a loaded object without losing the query-free creator and public paths."""
    user = resolve_user_for_user_can(user_val)
    if user is None or is_deactivated(user):
        return False
    # A wall beats the public flag, authorship and every grant.
    if ethical_walls.walled(user, instance, permission):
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

    names = get_users_permissions_for_obj(user, instance, include_group_permissions)
    granted = from_codenames(names, instance._meta.model_name)
    readable = public or P.READ in granted
    if permission == P.READ or not allows(granted | {P.READ}, permission):
        return permission == P.READ and readable
    return readable or is_shown_by_public_corpus(user, instance)


def get_users_permissions_for_obj(user, instance, include_group_permissions=True):
    """The permission codenames ``user`` has on ``instance``, READ included when the
    row is public. Superusers get no more than anyone else.

    A request looks its grants up once (``shared/grant_cache.py``).
    """
    name = instance._meta.model_name
    public = {f"read_{name}"} if getattr(instance, "is_public", False) else set()
    if grant_table(type(instance)) is not None:
        granted = granted_codenames(
            user, instance, include_groups=include_group_permissions
        )
        return public | granted
    # A model without grant tables, such as AnnotationLabel: its creator may do all.
    # A visitor has no id, and some models have no creator.
    if user.id is not None and getattr(instance, "creator_id", None) == user.id:
        return {f"{verb}_{name}" for verb in ("create", "read", "update", "remove")}
    return public


def is_locked_by_other(user, instance):
    """A row someone else is working on cannot be edited or deleted."""
    holder_id = getattr(instance, "user_lock_id", None)
    return holder_id is not None and holder_id != getattr(user, "id", None)
