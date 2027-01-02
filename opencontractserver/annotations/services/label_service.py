"""``AnnotationLabel`` service: changing labels that other content carries, and which
labels a label set has.

A label has one creator, but sits in shared label sets and on other people's
annotations. Renaming it renames it there too, and deleting it deletes every
row that carries it. So being the creator is not enough for either.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import transaction

from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.annotations.services.label_rules import LabelRules
from opencontractserver.shared.services.authorization.labels import label_reaches_beyond
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import is_creator
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.shared.services.records import RecordService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user


class LabelService(LabelRules):
    """Update and delete checks for labels, in one place for every caller.

    Whoever may update a label set adds labels to it and takes them out.
    """

    NOT_FOUND = "Label not found"
    SET_NOT_FOUND = "LabelSet matching query does not exist."
    READ_ONLY = "Cannot %s read-only labels"
    IN_USE = "This label is in a label set or on content that you cannot change."

    @staticmethod
    def create_label_set(user: Any, **fields: Any) -> LabelSet:
        """A label set of ``user``, without a label so far."""
        label_set = LabelSet.objects.create(creator=user, **fields)
        set_permissions_for_obj_to_user(
            user, label_set, [PermissionTypes.CRUD], is_new=True
        )
        return label_set

    @classmethod
    def require_change(
        cls,
        user: Any,
        label_id: Any,
        action: PermissionTypes,
    ) -> ServiceResult[AnnotationLabel]:
        """Fetch a label the user may change with ``action`` (UPDATE or DELETE).

        A label that is missing, hidden, or somebody else's gives one error.
        Only its creator is told why a label they own cannot be changed.
        """
        label = cls.get_or_none(AnnotationLabel, label_id, user)
        if label is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if label.read_only:  # Nobody changes it, so this is not for the audit trail.
            if not is_creator(user, label):
                return ServiceResult.failure(cls.NOT_FOUND)
            return ServiceResult.failure(cls.READ_ONLY % action.value.lower())
        if not cls.owns(user, label, action):
            return ServiceResult.failure(cls.NOT_FOUND)
        if label_reaches_beyond(user, label, action):
            cls.refused(user, label, action)
            return ServiceResult.failure(cls.IN_USE)
        return ServiceResult.success(label)

    @classmethod
    def update(
        cls, user: Any, label_id: Any, serializer: Any, data: dict[str, Any]
    ) -> ServiceResult[AnnotationLabel]:
        """Change a label as ``RecordService.update`` does, if ``require_change`` lets."""
        result = cls.require_change(user, label_id, PermissionTypes.UPDATE)
        if not result.ok:
            return result
        return ServiceResult.success(
            RecordService.update(user, AnnotationLabel, label_id, serializer, data)
        )

    @classmethod
    def delete_labels(cls, user: Any, label_ids: Iterable[Any]) -> ServiceResult[int]:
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
                    cls.refused(user, AnnotationLabel, delete, pk=pk, among=open_ones)
                return ServiceResult.failure(cls.NOT_FOUND)
            labels = []
            for label_id in ids:
                result = cls.require_change(user, label_id, PermissionTypes.DELETE)
                if result.value is None:
                    return ServiceResult.failure(result.error)
                labels.append(result.value)
            if kept := cls.require_all_deletable(labels, user):
                return ServiceResult.failure(kept)
            for label in labels:
                cls.log_action("Deleted", label, user)
                label.delete()
        return ServiceResult.success(len(labels))

    @classmethod
    def add_to_set(
        cls, user: Any, label_set_pk: Any, label: Any
    ) -> ServiceResult[AnnotationLabel]:
        """Create a label in a label set. ``label`` is a serializer with what it is to be.

        Raises what that raises if there can be no label like this.
        """
        label_set = cls.get_or_none(
            LabelSet, label_set_pk, user, PermissionTypes.UPDATE
        )
        if label_set is None:
            return ServiceResult.failure(cls.SET_NOT_FOUND)
        label.is_valid(raise_exception=True)
        added = label.save()
        label_set.annotation_labels.add(added)
        return ServiceResult.success(added)

    @classmethod
    def remove_from_set(
        cls, user: Any, label_set_pk: Any, label_pks: Iterable[int]
    ) -> ServiceResult[None]:
        """Take labels out of a label set. They are not deleted.

        One that is not in it, or that is behind a wall, makes no difference.
        """
        label_set = cls.get_or_none(
            LabelSet, label_set_pk, user, PermissionTypes.UPDATE
        )
        if label_set is None:
            return ServiceResult.failure(cls.SET_NOT_FOUND)
        wanted = set(label_pks)
        shown = cls.unscreened_labels(user, label_set).filter(pk__in=wanted)
        members = set(shown.values_list("pk", flat=True))
        cls.went_without(user, AnnotationLabel, wanted - members)
        label_set.annotation_labels.remove(*members)
        return ServiceResult.success(None)


also_decides(
    "annotations.AnnotationLabel",
    "rename it, for everything that has it",
    "annotations/services/label_service.py::require_change",
    lambda user, label: LabelService.require_change(
        user, label.pk, PermissionTypes.UPDATE
    ).ok,
)
also_decides(
    "annotations.AnnotationLabel",
    "delete it, with everything that has it",
    "annotations/services/label_service.py::require_change",
    lambda user, label: LabelService.require_change(
        user, label.pk, PermissionTypes.DELETE
    ).ok,
)
