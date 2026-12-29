"""Permission-annotation field resolvers (``myPermissions`` /
``isPublished`` / ``objectSharedWith``).
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

import strawberry
from django.contrib.auth import get_user_model

from config.graphql._util import coerce_str
from config.graphql.core.pages import answer_for_page, is_listed
from opencontractserver.shared.grant_cache import (
    grant_table,
    model_permission_grants,
)
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services.authorization.actions import (
    CRUD,
    INHERITED,
    VERBS,
)
from opencontractserver.shared.services.authorization.annotation_rights import (
    row_rights,
)
from opencontractserver.shared.services.authorization.policies import (
    load_for_flags,
    published,
    takes_grants,
)
from opencontractserver.shared.services.authorization.roles import (
    is_creator,
    site_admin,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes

User = get_user_model()

# Strawberry builds the wire scalar dynamically around Python object.
if TYPE_CHECKING:
    GenericScalar = object
else:
    from config.graphql.core.scalars import GenericScalar


def get_anonymous_user_id() -> int | None:
    """The account of visitors. One lookup a request, also when there is none."""
    memo = request_memo("account of visitors")
    if "id" not in memo:
        try:
            memo["id"] = User.get_anonymous().id  # type: ignore[attr-defined]
        except Exception:
            memo["id"] = None
    return memo["id"]


def resolve_diagnostics(row: Any, info: Any, field: str) -> str | None:
    """A log or traceback of ``row``, for whoever it belongs to and site administrators.

    Logs name files and hosts, so not everyone who reads the row gets them. The log of
    a cell also holds its prompt and the text it was looked up in.
    """
    user = info.context.user
    if not (is_creator(user, row) or site_admin(user)):
        return None
    return coerce_str(getattr(row, field))


def viewer_rights(row: Any, info: Any) -> set[PermissionTypes]:
    """What the viewer may do with ``row``. Worked out once for all rows of a page."""
    user = info.context.user
    return answer_for_page(
        row, info, "rights", lambda rows: BaseService.rights(rows, user)
    )


def viewer_may(row: Any, info: Any, action: PermissionTypes) -> bool:
    """One of the ``viewer_rights``. A row that is on no page needs only this check."""
    if is_listed(row):
        return action in viewer_rights(row, info)
    return BaseService.user_has(row, info.context.user, action)


def resolve_my_permissions(instance: Any, info: Any) -> list[str]:
    """What the viewer may do with ``instance``, as names like ``update_corpus``.

    These are the answers of ``user_can``, whatever they rest on: authorship, a grant,
    the public flag or a parent. They are worked out once for all rows of a page.
    """
    context = info.context
    user = getattr(context, "user", None)
    if user is None:
        return []
    if user.is_authenticated and user.id == get_anonymous_user_id():
        return []
    model_name = instance._meta.model_name

    if hasattr(instance, "_can_create"):
        # A list of one document brought the flags along (``project_rights``).
        held = {
            action
            for action in VERBS
            if getattr(instance, f"_can_{action.name.lower()}", False)
        }
    elif model_name in ("annotation", "relationship"):
        answer_for_page(
            instance,
            info,
            "loaded for flags",
            lambda rows: load_for_flags(rows, user) or {},
        )
        flags = row_rights(instance, user)
        held = {action for action in INHERITED if flags.permits(action)}
    else:
        held = viewer_rights(instance, info)
        if not takes_grants(type(instance)):
            # Sharing and publishing are for rows with grants.
            return sorted(f"{VERBS[action]}_{model_name}" for action in held & CRUD)
    names = {f"{VERBS[action]}_{model_name}" for action in held}
    # Whoever publishes any row of a model holds that right on the model itself.
    publish = f"publish_{model_name}"
    if f"{instance._meta.app_label}.{publish}" in model_permission_grants(user):
        names.add(publish)
    return sorted(names)


def resolve_object_shared_with(instance: Any, info: Any) -> list[dict[str, Any]]:
    """Only users allowed to manage sharing may enumerate collaborators."""
    user = getattr(info.context, "user", None)
    table = grant_table(type(instance))
    if (
        table is None
        or user is None
        or not user.is_authenticated
        or user.pk == get_anonymous_user_id()
        or not hasattr(type(instance).objects, "user_can")
        or not viewer_may(instance, info, PermissionTypes.PERMISSION)
    ):
        return []

    def load(rows: list[Any]) -> dict[Any, list[dict[str, Any]]]:
        managed = [
            row.pk for row in rows if viewer_may(row, info, PermissionTypes.PERMISSION)
        ]
        shared: defaultdict[Any, dict[int, dict[str, Any]]] = defaultdict(dict)
        grants = table.objects.filter(content_object__in=managed)
        for pk, user_id, slug, codename in grants.values_list(
            "content_object_id", "user_id", "user__slug", "permission__codename"
        ):
            entry = shared[pk].setdefault(
                user_id, {"id": user_id, "slug": slug, "permissions": []}
            )
            entry["permissions"].append(codename)
        return {pk: list(people.values()) for pk, people in shared.items()}

    return answer_for_page(instance, info, "shared with", load) or []


def resolve_is_published(instance: Any, info: Any) -> bool:
    """Port of ``AnnotatePermissionsForReadMixin.resolve_is_published``."""

    def load(rows: list[Any]) -> dict[Any, bool]:
        return dict.fromkeys(published(rows), True)

    return bool(answer_for_page(instance, info, "published", load))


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
