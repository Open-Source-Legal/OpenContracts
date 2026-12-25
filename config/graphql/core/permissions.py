"""Permission-annotation field resolvers (``myPermissions`` /
``isPublished`` / ``objectSharedWith``).

Permission metadata is cached per actor and model on the request. Inherited
rows use the parent and source policy, including in mutation payloads.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import strawberry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from config.graphql.core.pages import listed_with
from opencontractserver.shared.grant_cache import (
    GrantSnapshot,
    model_permission_grants,
)
from opencontractserver.shared.prefetch_attrs import (
    load_permission_prefetches,
    permission_prefetch,
)
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services.authorization.labels import (
    label_sets,
    shown_label_sets,
)
from opencontractserver.utils.permissioning import get_users_permissions_for_obj

User = get_user_model()

# Strawberry builds the wire scalar dynamically around Python object.
if TYPE_CHECKING:
    GenericScalar = object
else:
    from config.graphql.core.scalars import GenericScalar

logger = logging.getLogger(__name__)

# Sentinel cached when ``User.get_anonymous()`` raises, so subsequent calls in
# the same request short-circuit instead of retrying the failing lookup N times.
_ANON_USER_LOOKUP_FAILED: int = -1


def get_anonymous_user_id(info: Any) -> int | None:
    """Return the anonymous-user pk, cached on the request."""
    cached = getattr(info.context, "_anon_user_id", None)
    if cached == _ANON_USER_LOOKUP_FAILED:
        return None
    if cached is not None:
        return cached
    try:
        anon_id = User.get_anonymous().id  # type: ignore[attr-defined]
    except Exception:
        try:
            info.context._anon_user_id = _ANON_USER_LOOKUP_FAILED
        except AttributeError:
            # Frozen/immutable context (some tests) — skip the memo.
            pass
        return None
    try:
        info.context._anon_user_id = anon_id
    except AttributeError:
        # Frozen/immutable context (some tests) — skip the memo.
        pass
    return anon_id


def get_permissions_for_user_on_model_in_app(
    app_name: str, model_name: str, user: Any
) -> dict[str, Any]:
    """Names of the model's permissions by ID, and whether ``user`` may publish any."""
    if not user:
        return {"this_model_permission_id_map": {}, "can_publish": False}
    model_type = ContentType.objects.get_by_natural_key(app_name, model_name)
    names = Permission.objects.filter(content_type=model_type)
    return {
        "this_model_permission_id_map": dict(names.values_list("id", "codename")),
        "can_publish": f"{app_name}.publish_{model_name}"
        in model_permission_grants(user),
    }


def _permission_annotations(info: Any) -> dict[str, Any]:
    """The per-request actor/model permission-metadata cache."""
    annotations = getattr(info.context, "permission_annotations", None)
    if annotations is None:
        annotations = {}
        try:
            info.context.permission_annotations = annotations
        except AttributeError:
            # Frozen/immutable context — fall back to an uncached dict.
            pass
    return annotations


def _annotations_for_model(info: Any, instance: Any) -> dict[str, Any]:
    """Memoise actor/model metadata using the shared grant-snapshot lifetime."""
    model_name = instance._meta.model_name
    app_label = instance._meta.app_label
    user = getattr(info.context, "user", None)
    key = f"{app_label}.{model_name}:{getattr(user, 'id', None)}"
    annotations = _permission_annotations(info)
    connection = transaction.get_connection(instance._state.db)
    cached = annotations.get(key)
    if cached is None or not cached[0].valid(connection):
        snapshot = GrantSnapshot(connection, user_id=getattr(user, "id", None))
        metadata = get_permissions_for_user_on_model_in_app(app_label, model_name, user)
        annotations[key] = snapshot, metadata
    return annotations[key][1]


def is_shown_label_set(label_set: Any, info: Any) -> bool:
    """Whether a public corpus shows ``label_set``. One query for all of a request."""
    user = info.context.user
    memo = request_memo(info.context, "label sets of public corpuses")
    if user.id not in memo:
        memo[user.id] = set(shown_label_sets(user))
    return label_set.pk in memo[user.id]


def rights_through_corpus(label_set: Any, info: Any) -> list[str]:
    """READ and UPDATE on a set that was made for a corpus. Two queries a request."""
    if label_set.corpus_id is None:
        return []
    from opencontractserver.annotations.models import LabelSet
    from opencontractserver.shared.services.authorization.actions import VERBS
    from opencontractserver.types.enums import PermissionTypes

    user = info.context.user
    memo = request_memo(info.context, "label sets made for a corpus")
    if user.id not in memo:
        made_for_one = LabelSet.objects.filter(corpus__isnull=False)
        memo[user.id] = {
            f"{VERBS[action]}_labelset": set(
                made_for_one.filter(label_sets(user, action)).values_list(
                    "pk", flat=True
                )
            )
            for action in (PermissionTypes.READ, PermissionTypes.UPDATE)
        }
    return [name for name, ids in memo[user.id].items() if label_set.pk in ids]


def resolve_my_permissions(instance: Any, info: Any) -> list[str]:
    """Port of ``AnnotatePermissionsForReadMixin.resolve_my_permissions``."""
    anon_id = get_anonymous_user_id(info)
    context = info.context
    user = None

    if context is not None and hasattr(context, "user"):
        user = context.user
        if anon_id is not None and user.id == anon_id:
            return []

    model_name = instance._meta.model_name

    # Pre-computed permissions from the query optimizer (Annotation,
    # Relationship, DocumentRelationship).
    if model_name in [
        "annotation",
        "relationship",
        "documentrelationship",
    ] and hasattr(instance, "_can_read"):
        permissions: set[str] = set()
        if getattr(instance, "_can_read", False):
            permissions.add(f"read_{model_name}")
        if getattr(instance, "_can_create", False):
            permissions.add(f"create_{model_name}")
        if getattr(instance, "_can_update", False):
            permissions.add(f"update_{model_name}")
        if getattr(instance, "_can_delete", False):
            permissions.add(f"remove_{model_name}")
        if getattr(instance, "_can_comment", False):
            permissions.add(f"comment_{model_name}")
        if getattr(instance, "_can_publish", False):
            permissions.add(f"publish_{model_name}")
        return list(permissions)

    if model_name in ("annotation", "relationship"):
        from opencontractserver.shared.services.authorization.actions import (
            INHERITED,
            VERBS,
        )
        from opencontractserver.shared.services.authorization.annotations import (
            row_rights,
        )

        rights = row_rights(instance, user, context)
        return [
            f"{VERBS[action]}_{model_name}"
            for action in INHERITED
            if rights.permits(action)
        ]

    from opencontractserver.shared.services.authorization.policies import POLICIES

    policy = POLICIES.get(instance._meta.label_lower)
    if (
        policy is not None
        and not policy.grants
        and hasattr(type(instance).objects, "user_can")
    ):
        from opencontractserver.shared.services.authorization.actions import CRUD, VERBS
        from opencontractserver.shared.services.base import BaseService

        # Nothing is stored for it, so ask the rule: a note, or the document
        # relationship that a mutation returns. Lists of those bring the flags above.
        return [
            f"{VERBS[action]}_{model_name}"
            for action in CRUD
            if BaseService.user_has(instance, user, action, request=context)
        ]

    # Models without object-permission tables (creator-based, e.g. AnnotationLabel).
    if user is not None and not hasattr(
        instance, f"{model_name}userobjectpermission_set"
    ):
        return list(get_users_permissions_for_obj(user, instance))

    permissions = set()

    if instance.is_public or (
        model_name == "labelset" and is_shown_label_set(instance, info)
    ):
        permissions.add(f"read_{model_name}")
    if model_name == "labelset":
        permissions.update(rights_through_corpus(instance, info))

    try:
        if user:
            try:
                model_permissions = _annotations_for_model(info, instance)

                this_model_permission_id_map = model_permissions.get(
                    "this_model_permission_id_map", {}
                )
                can_publish_model_type = model_permissions.get("can_publish", False)

                # Grants are loaded once for all the rows listed with this one,
                # unless the queryset prefetched them already.
                load_permission_prefetches(listed_with(instance), user)
                this_user_perms = permission_prefetch(instance, user.id)
                this_users_group_perms = permission_prefetch(
                    instance, user.id, groups=True
                )

                for rows, source in (
                    (this_user_perms, "this_user_perm"),
                    (this_users_group_perms, "this_users_group_perms"),
                ):
                    for perm in rows:
                        try:
                            permissions.add(
                                this_model_permission_id_map[perm.permission_id]
                            )
                        except Exception as e:
                            logger.warning(
                                f"resolve_my_permissions() - Error trying to add "
                                f"{source} to model_permission_id_map: {e}"
                            )

                if can_publish_model_type:
                    permissions.add(f"publish_{model_name}")

            except Exception as e:
                logger.error(
                    f"resolve_my_permissions() - Error getting my_permissions: {e}"
                )
    except Exception as e:
        logger.error(
            f"resolve_my_permissions() - unexpected failure in outer try/except: {e}"
        )

    return list(permissions)


def resolve_object_shared_with(instance: Any, info: Any) -> list[dict[str, Any]]:
    """Only users allowed to manage sharing may enumerate collaborators."""
    from opencontractserver.shared.services.base import BaseService
    from opencontractserver.types.enums import PermissionTypes

    user = getattr(info.context, "user", None)
    grants = getattr(
        instance, f"{instance._meta.model_name}userobjectpermission_set", None
    )
    if (
        grants is None
        or user is None
        or not user.is_authenticated
        or user.pk == get_anonymous_user_id(info)
        or not hasattr(type(instance).objects, "user_can")
        or not BaseService.user_has(instance, user, PermissionTypes.PERMISSION)
    ):
        return []

    collaborators: dict[int, dict[str, Any]] = {}
    for user_id, slug, codename in grants.values_list(
        "user_id", "user__slug", "permission__codename"
    ):
        entry = collaborators.setdefault(
            user_id, {"id": user_id, "slug": slug, "permissions": []}
        )
        entry["permissions"].append(codename)
    return list(collaborators.values())


def resolve_is_published(instance: Any, info: Any) -> bool:
    """Port of ``AnnotatePermissionsForReadMixin.resolve_is_published``."""
    from opencontractserver.shared.services.authorization.standard import is_published

    return is_published(instance)


# Each type needs a fresh StrawberryField. Keep the typed resolver and wire
# name together here so the per-type schema order and nullability stay stable.


def my_permissions_field():
    def my_permissions(root: Any, info: strawberry.Info) -> GenericScalar | None:
        return resolve_my_permissions(root, info)

    return strawberry.field(name="myPermissions", resolver=my_permissions)


def is_published_field():
    def is_published(root: Any, info: strawberry.Info) -> bool | None:
        return resolve_is_published(root, info)

    return strawberry.field(name="isPublished", resolver=is_published)


def object_shared_with_field():
    def object_shared_with(root: Any, info: strawberry.Info) -> GenericScalar | None:
        return resolve_object_shared_with(root, info)

    return strawberry.field(name="objectSharedWith", resolver=object_shared_with)
