"""``AnnotationLabel`` service: changing labels that other content carries.

A label has one creator, but sits in shared label sets and on other people's
annotations. Renaming it renames it there too, and deleting it deletes every
row that carries it. So being the creator is not enough for either.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import transaction

from opencontractserver.annotations.models import AnnotationLabel
from opencontractserver.shared.services.authorization import log_attempt
from opencontractserver.shared.services.authorization.annotations import (
    label_reaches_beyond,
)
from opencontractserver.shared.services.authorization.roles import authored, is_creator
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes


class LabelService(BaseService):
    """Update and delete checks for labels, in one place for every caller."""

    NOT_FOUND = "Label not found"
    READ_ONLY = "Cannot %s read-only labels"
    IN_USE = "This label is in a label set or on content that you cannot change."

    @classmethod
    def require_change(
        cls,
        user: Any,
        label_id: Any,
        action: PermissionTypes,
        *,
        request: Any = None,
    ) -> ServiceResult[AnnotationLabel]:
        """Fetch a label the user may change with ``action`` (UPDATE or DELETE).

        A label that is missing, hidden, or somebody else's gives one error.
        Only its creator is told why a label they own cannot be changed.
        """
        label = cls.get_or_none(AnnotationLabel, label_id, user, request=request)
        if label is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if label.read_only:  # Nobody changes it, so this is not for the audit trail.
            if not is_creator(user, label):
                return ServiceResult.failure(cls.NOT_FOUND)
            return ServiceResult.failure(cls.READ_ONLY % action.value.lower())
        if not authored(user, label, action):
            return ServiceResult.failure(cls.NOT_FOUND)
        if label_reaches_beyond(user, label, action):
            return ServiceResult.failure(cls.IN_USE)
        return ServiceResult.success(label)

    @classmethod
    def delete_labels(
        cls, user: Any, label_ids: Iterable[Any], *, request: Any = None
    ) -> ServiceResult[int]:
        """Delete every label in ``label_ids``, or none of them."""
        wanted = {int(label_id) for label_id in label_ids}
        with transaction.atomic():
            # No new use can commit between the check and the delete. One that
            # commits after the delete fails, because the label is gone.
            ids = list(
                AnnotationLabel.objects.select_for_update()
                .filter(pk__in=wanted, creator=user)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            if len(ids) != len(wanted):
                delete = PermissionTypes.DELETE
                open_ones = AnnotationLabel.objects.filter(read_only=False)
                for pk in wanted - set(ids):
                    log_attempt(user, AnnotationLabel, pk, delete, among=open_ones)
                return ServiceResult.failure(cls.NOT_FOUND)
            labels = []
            for label_id in ids:
                result = cls.require_change(
                    user, label_id, PermissionTypes.DELETE, request=request
                )
                if result.value is None:
                    return ServiceResult.failure(result.error)
                labels.append(result.value)
            for label in labels:
                cls.log_action("Deleted", label, user)
                label.delete()
        return ServiceResult.success(len(labels))
