"""Rows whose fields a REST framework serializer checks: making, changing and deleting one.

For models without more to it than that. What somebody may do is up to the policy of the
model. Whoever may not read a row gets the error for a missing one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.db import transaction
from rest_framework import serializers

from opencontractserver.constants.permissioning import REFERENCE_NOT_FOUND
from opencontractserver.shared.db_utils import lock_current
from opencontractserver.shared.services.authorization.standard import is_locked_by_other
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class RecordService(BaseService):
    """The methods return the row, and raise if they refuse."""

    @classmethod
    def create(cls, user: Any, serializer: Any, data: dict[str, Any]) -> Any:
        """A new row of ``user``, who gets the rights to it."""
        checked = serializer(data={**data, "creator": user.pk})
        checked.is_valid(raise_exception=True)
        row = checked.save()
        set_permissions_for_obj_to_user(user, row, [PermissionTypes.CRUD], is_new=True)
        return row

    @classmethod
    def update(
        cls,
        user: Any,
        model: Any,
        pk: Any,
        serializer: Any,
        data: dict[str, Any],
        *,
        serializer_context: dict[str, Any] | None = None,
    ) -> Any:
        """Change a row. It stays with whoever made it: UPDATE makes nobody its owner."""
        found = cls._named(user, model, pk, PermissionTypes.UPDATE)
        kept = {k: v for k, v in data.items() if k not in ("creator", "creator_id")}
        with transaction.atomic():
            row = lock_current(found)
            if is_locked_by_other(user, row):
                raise PermissionError(
                    "Specified object is locked by another user. "
                    "Cannot be updated / edited."
                )
            if getattr(row, "backend_lock", False):
                raise serializers.ValidationError(
                    "This object has been locked by the backend for processing. "
                    "You cannot edit it at the moment."
                )
            refusal = cls.require_permission(
                row,
                user,
                PermissionTypes.UPDATE,
                error_message="You do not have permission to modify this object",
            )
            if refusal:
                raise PermissionError(refusal)
            checked = serializer(
                row, data=kept, partial=True, context=serializer_context or {}
            )
            checked.is_valid(raise_exception=True)
            checked.save()
        return row

    @classmethod
    def delete(
        cls,
        user: Any,
        model: Any,
        pk: Any,
        *,
        delete: Callable[[Any, Any], None] | None = None,
    ) -> None:
        """Delete a row, unless something that has to stay would go too.

        ``delete(user, row)`` is for a model with rules of its own about that. It raises if
        it refuses.
        """
        row = cls._named(user, model, pk, PermissionTypes.DELETE)
        if is_locked_by_other(user, row):
            raise PermissionError(
                "Specified object is locked by another user. Cannot be deleted."
            )
        refusal = cls.require_permission(
            row,
            user,
            PermissionTypes.DELETE,
            error_message=(
                "You do not have sufficient permissions to delete requested object"
            ),
        )
        if refusal:
            raise PermissionError(refusal)
        if delete is not None:
            delete(user, row)
            return
        if kept := cls.require_deletable(row, user):
            raise PermissionError(kept)
        row.delete()

    @classmethod
    def _named(cls, user: Any, model: Any, pk: Any, action: PermissionTypes) -> Any:
        row = cls.get_or_none(model, pk, user, wanted_for=action)
        if row is None:
            raise model.DoesNotExist(f"{model.__name__} matching query does not exist.")
        return row

    @classmethod
    def check_reference(cls, user: Any, model: Any, field: str, pk: Any) -> None:
        """Whether ``user`` can read what ``field`` of a ``model`` row is to point at.

        Being allowed to change a row is no reason to attach a private one of somebody
        else, and so to show it.
        """
        related = model._meta.get_field(field).related_model
        if cls.get_or_none(related, pk, user) is None:
            raise serializers.ValidationError({field: REFERENCE_NOT_FOUND})
