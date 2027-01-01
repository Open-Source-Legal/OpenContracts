"""Default object access. The public flag contributes READ only.

A public corpus shows its label set, and the labels in it, to its readers.

Ethical walls, when enforced, override every rule in this module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Exists, OuterRef, Q

from opencontractserver.corpuses.models import Corpus
from opencontractserver.shared.db_utils import CompiledOnce, without_tree_walk
from opencontractserver.shared.grant_cache import grant_table, granted_codenames
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.user_can_mixin import (
    is_deactivated,
    resolve_user_for_user_can,
)
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .actions import VERBS, allows, components, from_codenames

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from django.db.models import Model

    from opencontractserver.users.models import User as UserModel


def grant_ids(model, user, *, groups=False, action=P.READ):
    """Direct or group grant IDs, for ``__in``. An explicit None selects grants of any kind.

    One subquery for the whole request. It says whose grants it wants, not which there are.
    """
    table = grant_table(model, groups=groups)
    if table is None:
        return []
    memo = request_memo("grant subqueries")
    key = (user.pk, model, groups, action)
    if key not in memo:
        actor = (
            {"group_id__in": user.groups.values("pk")}
            if groups
            else {"user_id": user.pk}
        )
        if action is not None:
            actor["permission__codename"] = f"{VERBS[action]}_{model._meta.model_name}"
        rows = table.objects.filter(**actor).values("content_object_id")
        memo[key] = CompiledOnce(rows)
    return memo[key]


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


def authorized(model, user, action):
    """Match creator or explicit grants for ``action``. Only READ can be public.

    A bundle such as CRUD takes all that is in it, as in ``can_access``. Nobody changes
    what they cannot read, so any action takes READ as well.
    A public corpus also shows its label set (``shown_by_public_corpus``).
    An ethical wall overrides all of them (see ``ethical_walls.fence``), and a
    deactivated account has none.
    """
    if is_deactivated(user):
        return Q(pk__in=[])
    allowed = Q()
    for needed in sorted(components(action) | {P.READ}):
        allowed &= _own_rights(model, user, needed)
    return allowed & ethical_walls.fence(model, user, action)


def _own_rights(model, user, action):
    """What ``authorized`` says about a single action, before walls."""
    allowed = _without_grants(user, action)
    if user is not None and not user.is_anonymous:
        allowed |= Q(pk__in=grant_ids(model, user, action=action))
        allowed |= Q(pk__in=grant_ids(model, user, groups=True, action=action))
    if action == P.READ:
        shown = shown_by_public_corpus(model, user)
        if shown is not None:
            allowed |= shown
    return allowed


def readable(model, user):
    return authorized(model, user, P.READ)


def readable_but_for_walls(model, user):
    """For the pipeline, which walls do not stop, and for what outlives a deleted row:
    the walls around that row are handed down."""
    return _own_rights(model, user, P.READ)


def authorized_rows(model, user, action):
    """Rows of ``model`` that allow ``action``, in no order. Usually a subquery."""
    return without_tree_walk(model.objects.filter(authorized(model, user, action)))


def readable_rows(model, user):
    return authorized_rows(model, user, P.READ)


def can_access(
    user_val: int | str | UserModel | AnonymousUser | None,
    instance: Model,
    permission: P,
) -> bool:
    """``authorized`` for a loaded row."""
    user = resolve_user_for_user_can(user_val)
    if user is None or is_deactivated(user):
        return False
    # A wall beats the public flag, authorship and every grant.
    if ethical_walls.walled(user, instance, permission):
        return False
    return holds(user, instance, permission)


def holds(user, instance, permission: P) -> bool:
    """What the row itself gives to ``user``: authorship, a grant, the public flag.

    ``can_access`` without the walls, for ``policies``, which has asked about them. The
    creator and the public flag take no query.
    """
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

    names = get_users_permissions_for_obj(user, instance)
    granted = from_codenames(names, instance._meta.model_name)
    readable = public or P.READ in granted
    if permission == P.READ or not allows(granted | {P.READ}, permission):
        return permission == P.READ and readable
    return readable or is_shown_by_public_corpus(user, instance)


def get_users_permissions_for_obj(user, instance):
    """The permission codenames ``user`` has on ``instance``, READ included when the
    row is public. Superusers get no more than anyone else.

    A request looks its grants up once (``shared/grant_cache.py``).
    """
    name = instance._meta.model_name
    public = {f"read_{name}"} if getattr(instance, "is_public", False) else set()
    if grant_table(type(instance)) is not None:
        return public | granted_codenames(user, instance)
    # A model without grant tables, such as AnnotationLabel: its creator may do all.
    # A visitor has no id, and some models have no creator.
    if user.id is not None and getattr(instance, "creator_id", None) == user.id:
        return {f"{verb}_{name}" for verb in ("create", "read", "update", "remove")}
    return public


def granted_to_groups(row, users) -> Q:
    """``Q`` on ``users`` matching those with READ on ``row`` through a group."""
    grants = grant_table(type(row), groups=True).objects.filter(
        content_object=row,
        permission__codename=f"{VERBS[P.READ]}_{row._meta.model_name}",
    )
    members = users.model.groups.through.objects.filter(
        group_id__in=grants.values("group_id")
    )
    return Q(pk__in=members.values("user_id"))


def shared_with(row, users) -> Q:
    """``Q`` on ``users`` matching who made ``row``, and those with READ on it by a grant,
    their own or that of a group."""
    direct = grant_table(type(row)).objects.filter(
        content_object=row,
        permission__codename=f"{VERBS[P.READ]}_{row._meta.model_name}",
    )
    return (
        Q(pk=row.creator_id)
        | Q(pk__in=direct.values("user_id"))
        | granted_to_groups(row, users)
    )


def readers_among(users, row):
    """``readable`` the other way around: those of ``users`` who can read ``row``.

    ``users`` is a query for active accounts, and ``row`` of a model with grants. The
    labels that a public corpus shows are left out.
    """
    if not row.is_public:
        users = users.filter(shared_with(row, users))
    return users.exclude(ethical_walls.walled_people(row))


def is_locked_by_other(user, instance):
    """A row someone else is working on cannot be edited or deleted."""
    holder_id = getattr(instance, "user_lock_id", None)
    return holder_id is not None and holder_id != getattr(user, "id", None)
