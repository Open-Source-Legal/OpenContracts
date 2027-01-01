"""Generated strawberry GraphQL module (graphene migration).

Shape-generated from the graphene schema; stub functions marked PORT(...)
carry the ported business logic. See config/graphql_new/manifest.json.
"""

# mypy: disable-error-code="name-defined, valid-type, arg-type"
#   Code-generation artifacts of the strawberry schema bindings that
#   mypy's static pass cannot resolve, NOT real typing defects:
#     name-defined / valid-type — ``Annotated["XType", strawberry.lazy(...)]``
#       forward-reference strings + the runtime-generated ``*Connection``
#       types (``make_connection_types``).
#     arg-type — resolvers construct result types with ``to_global_id()``
#       (``str``) for ``strawberry.ID`` fields and return Django MODEL
#       instances where the field annotation names the strawberry type
#       (the graphene-django resolver contract). Both are correct at
#       runtime. Hand-written config/graphql/core/* stays fully checked.
# flake8: noqa: E501, F821 — generated strawberry schema module.
# E501: long GraphQL field/argument ``description=`` strings and the
# single-line generated resolver signatures (black cannot split string
# literals). F821: ``Annotated["XType", strawberry.lazy(...)]`` /
# ``cast("QuerySet", ...)`` forward-reference STRINGS that pyflakes
# resolves as names — the whole point of strawberry.lazy is to avoid the
# import (which would then be F401). Both are code-generation artifacts,
# not defects; hand-written modules (config/graphql/core/*, security.py,
# testing.py, filters.py, …) stay fully linted.

from __future__ import annotations

import base64
import logging
from typing import Annotated

import strawberry
from django.conf import settings
from django.core.files.base import ContentFile
from rest_framework.serializers import ValidationError

from config.graphql._util import strip_unset
from config.graphql.annotation_serializers import LabelInputSerializer
from config.graphql.core.auth import require_authenticated
from config.graphql.core.mutations import (
    _drf_mutation_body,
    drf_deletion,
    drf_mutation,
    format_validation_error,
)
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.ratelimits import RateLimited, RateLimits, graphql_ratelimit
from config.graphql.serializers import LabelsetSerializer
from opencontractserver.annotations.models import AnnotationLabel, LabelSet
from opencontractserver.annotations.services import LabelService
from opencontractserver.shared.services.authorization import went_without
from opencontractserver.shared.services.authorization.labels import unscreened_labels
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.ids import from_global_id, to_global_id
from opencontractserver.utils.permissioning import (
    set_permissions_for_obj_to_user,
)

logger = logging.getLogger(__name__)


@graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM, group="mutate")
def _write_medium_rate_gate(root, info, **kwargs):
    """Rate-limit gate with the ``(root, info)`` shape core decorators expect.

    graphene applied ``@graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)``
    directly to the ``mutate`` classmethod; the strawberry mutate stubs take
    ``payload_cls`` first, so the decorator is hoisted onto this no-op and
    invoked at the top of the rate-limited stub. ``group="mutate"`` preserves
    the shared graphene bucket.
    """
    return None


@strawberry.type(name="CreateLabelset")
class CreateLabelset:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[LabelSetType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateLabelset", CreateLabelset, model=None)


@strawberry.type(name="UpdateLabelset")
class UpdateLabelset:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type("UpdateLabelset", UpdateLabelset, model=None)


@strawberry.type(name="DeleteLabelset")
class DeleteLabelset:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteLabelset", DeleteLabelset, model=None)


@strawberry.type(name="CreateLabelMutation")
class CreateLabelMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type("CreateLabelMutation", CreateLabelMutation, model=None)


@strawberry.type(name="UpdateLabelMutation")
class UpdateLabelMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type("UpdateLabelMutation", UpdateLabelMutation, model=None)


@strawberry.type(name="DeleteLabelMutation")
class DeleteLabelMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteLabelMutation", DeleteLabelMutation, model=None)


@strawberry.type(name="DeleteMultipleLabelMutation")
class DeleteMultipleLabelMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteMultipleLabelMutation", DeleteMultipleLabelMutation, model=None)


@strawberry.type(name="CreateLabelForLabelsetMutation")
class CreateLabelForLabelsetMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[
            AnnotationLabelType, strawberry.lazy("config.graphql.annotation_types")
        ]
    ) = strawberry.field(name="obj", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type(
    "CreateLabelForLabelsetMutation", CreateLabelForLabelsetMutation, model=None
)


@strawberry.type(name="RemoveLabelsFromLabelsetMutation")
class RemoveLabelsFromLabelsetMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type(
    "RemoveLabelsFromLabelsetMutation", RemoveLabelsFromLabelsetMutation, model=None
)


def _mutate_CreateLabelset(
    payload_cls, root, info, title, description, filename=None, base64_icon_string=None
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/label_mutations.py:51

    Port of CreateLabelset.mutate
    """
    # @login_required + @graphql_ratelimit(WRITE_MEDIUM) — inlined because the
    # mutate stub takes ``payload_cls`` first, breaking the ``(root, info)``
    # calling convention the core decorators expect.
    require_authenticated(info)
    _write_medium_rate_gate(root, info)

    if base64_icon_string is None:
        base64_icon_string = settings.DEFAULT_IMAGE

    ok = False
    obj = None

    try:
        user = info.context.user
        icon = ContentFile(
            base64.b64decode(
                base64_icon_string.split(",")[1]
                if "," in base64_icon_string[:32]
                else base64_icon_string
            ),
            name=filename if filename is not None else "icon.png",
        )
        obj = LabelSet(creator=user, title=title, description=description, icon=icon)
        obj.save()

        # Assign permissions for user to obj so it can be retrieved
        set_permissions_for_obj_to_user(user, obj, [PermissionTypes.CRUD], is_new=True)

        ok = True
        message = "Success"

    except Exception as e:
        message = f"Error creating labelset: {e}"

    return payload_cls(message=message, ok=ok, obj=obj)


def m_create_labelset(
    info: strawberry.Info,
    base64_icon_string: Annotated[
        str | None,
        strawberry.argument(
            name="base64IconString",
            description="Base64-encoded file string for the Labelset icon (optional).",
        ),
    ] = strawberry.UNSET,
    description: Annotated[
        str | None,
        strawberry.argument(
            name="description", description="Description of the Labelset."
        ),
    ] = strawberry.UNSET,
    filename: Annotated[
        str | None,
        strawberry.argument(name="filename", description="Filename of the document."),
    ] = strawberry.UNSET,
    title: Annotated[
        str, strawberry.argument(name="title", description="Title of the Labelset.")
    ] = strawberry.UNSET,
) -> CreateLabelset | None:
    kwargs = strip_unset(
        {
            "base64_icon_string": base64_icon_string,
            "description": description,
            "filename": filename,
            "title": title,
        }
    )
    return _mutate_CreateLabelset(CreateLabelset, None, info, **kwargs)


def m_update_labelset(
    info: strawberry.Info,
    description: Annotated[
        str | None,
        strawberry.argument(
            name="description", description="Description of the Labelset."
        ),
    ] = strawberry.UNSET,
    icon: Annotated[
        str | None,
        strawberry.argument(
            name="icon",
            description="Base64-encoded file string for the Labelset icon (optional).",
        ),
    ] = strawberry.UNSET,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
    title: Annotated[
        str, strawberry.argument(name="title", description="Title of the Labelset.")
    ] = strawberry.UNSET,
) -> UpdateLabelset | None:
    kwargs = strip_unset(
        {"description": description, "icon": icon, "id": id, "title": title}
    )
    return drf_mutation(
        payload_cls=UpdateLabelset,
        model=LabelSet,
        serializer=LabelsetSerializer,
        type_name="LabelSetType",
        pk_fields=(),
        lookup_field="id",
        root=None,
        info=info,
        kwargs=kwargs,
    )


def m_delete_labelset(
    info: strawberry.Info,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteLabelset | None:
    kwargs = strip_unset({"id": id})
    return drf_deletion(
        payload_cls=DeleteLabelset,
        model=LabelSet,
        lookup_field="id",
        root=None,
        info=info,
        kwargs=kwargs,
    )


def validate_new_label(
    user, **values: str | None
) -> tuple[LabelInputSerializer | None, str]:
    """A new label of the user's own, ready to save, or why no label can be like that.

    A value that is empty takes the model's default, except the text.
    """
    given = {name: value for name, value in values.items() if value}
    serializer = LabelInputSerializer(data={**given, "creator_id": user.id})
    try:
        serializer.is_valid(raise_exception=True)
    except ValidationError as error:
        return None, format_validation_error(error)
    return serializer, ""


def _create_label(user, **values: str | None) -> tuple[AnnotationLabel | None, str]:
    """Create a label of the user's own, or say why it cannot be created."""
    label, error = validate_new_label(user, **values)
    return (label.save() if label is not None else None), error


def m_create_annotation_label(
    info: strawberry.Info,
    color: Annotated[str | None, strawberry.argument(name="color")] = strawberry.UNSET,
    description: Annotated[
        str | None, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    icon: Annotated[str | None, strawberry.argument(name="icon")] = strawberry.UNSET,
    text: Annotated[str | None, strawberry.argument(name="text")] = strawberry.UNSET,
    type: Annotated[str | None, strawberry.argument(name="type")] = strawberry.UNSET,
) -> CreateLabelMutation | None:
    require_authenticated(info)
    _write_medium_rate_gate(None, info)
    label, error = _create_label(
        info.context.user,
        **strip_unset(
            {
                "color": color,
                "description": description,
                "icon": icon,
                "text": text,
                "label_type": type,
            }
        ),
    )
    if label is None:
        return CreateLabelMutation(ok=False, message=error)
    return CreateLabelMutation(
        ok=True,
        message="Success",
        obj_id=to_global_id("AnnotationLabelType", label.pk),
    )


def m_update_annotation_label(
    info: strawberry.Info,
    color: Annotated[str | None, strawberry.argument(name="color")] = strawberry.UNSET,
    description: Annotated[
        str | None, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    icon: Annotated[str | None, strawberry.argument(name="icon")] = strawberry.UNSET,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
    label_type: Annotated[
        str | None, strawberry.argument(name="labelType")
    ] = strawberry.UNSET,
    text: Annotated[str | None, strawberry.argument(name="text")] = strawberry.UNSET,
) -> UpdateLabelMutation | None:
    kwargs = strip_unset(
        {
            "color": color,
            "description": description,
            "icon": icon,
            "id": id,
            "label_type": label_type,
            "text": text,
        }
    )
    require_authenticated(info)
    _write_medium_rate_gate(None, info)
    result = LabelService.require_change(
        info.context.user,
        from_global_id(id)[1],
        PermissionTypes.UPDATE,
    )
    if not result.ok:
        return UpdateLabelMutation(ok=False, message=result.error, obj_id=None)
    # ``drf_mutation`` would count this request against the limit a second time.
    return _drf_mutation_body(
        payload_cls=UpdateLabelMutation,
        model=AnnotationLabel,
        serializer=LabelInputSerializer,
        type_name="AnnotationLabelType",
        pk_fields=(),
        lookup_field="id",
        info=info,
        kwargs=kwargs,
    )


def _delete_labels(payload_cls, info, label_ids):
    """Shared body of the single and the bulk label deletion."""
    require_authenticated(info)
    _write_medium_rate_gate(None, info)
    try:
        _, error = LabelService.delete_labels(
            info.context.user,
            [from_global_id(label_id)[1] for label_id in label_ids],
        )
    except (TypeError, ValueError):
        error = LabelService.NOT_FOUND
    return payload_cls(ok=not error, message=error or "Success")


def m_delete_annotation_label(
    info: strawberry.Info,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteLabelMutation | None:
    return _delete_labels(DeleteLabelMutation, info, [id])


def m_delete_multiple_annotation_labels(
    info: strawberry.Info,
    annotation_label_ids_to_delete: Annotated[
        list[str | None],
        strawberry.argument(
            name="annotationLabelIdsToDelete",
            description="List of ids of the labels to delete",
        ),
    ] = strawberry.UNSET,
) -> DeleteMultipleLabelMutation | None:
    return _delete_labels(
        DeleteMultipleLabelMutation, info, annotation_label_ids_to_delete
    )


def _mutate_CreateLabelForLabelsetMutation(
    payload_cls,
    root,
    info,
    labelset_id,
    text=None,
    description=None,
    color=None,
    icon=None,
    label_type=None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/label_mutations.py:236

    Port of CreateLabelForLabelsetMutation.mutate
    """
    # @login_required — inlined (mutate stub takes ``payload_cls`` first).
    require_authenticated(info)
    ok = False
    obj = None
    obj_id = None

    # Unified IDOR-safe message: missing pk, malformed pk, no READ, and
    # no UPDATE all collapse to a single response so the caller cannot
    # enumerate which labelsets exist.
    not_found_msg = (
        "Failed to create label for labelset due to error: "
        "LabelSet matching query does not exist."
    )

    try:
        labelset_pk = from_global_id(labelset_id)[1]
    except Exception:
        logger.warning(
            "CreateLabelForLabelsetMutation: malformed labelset_id=%s",
            labelset_id,
        )
        return payload_cls(obj=None, obj_id=None, message=not_found_msg, ok=False)

    # Permission check runs before validation so a non-owner cannot
    # distinguish "reached validation" from "denied" via different
    # error messages (IDOR mitigation — see
    # docs/permissioning/consolidated_permissioning_guide.md).
    # Phase D rule (#1658): READ is a precondition for UPDATE — the
    # IDOR-safe lookup helper enforces it; the explicit UPDATE check
    # below layers the write permission on top via the service layer.
    labelset = BaseService.get_or_none(
        LabelSet, labelset_pk, info.context.user, PermissionTypes.UPDATE
    )
    if labelset is None:
        logger.warning(
            "CreateLabelForLabelsetMutation: labelset not found or "
            "permission denied (labelset_id=%s)",
            labelset_id,
        )
        return payload_cls(obj=None, obj_id=None, message=not_found_msg, ok=False)

    try:
        obj, error = _create_label(
            info.context.user,
            text=text,
            description=description,
            color=color,
            icon=icon,
            label_type=label_type,
        )
        if obj is None:
            return payload_cls(obj=None, obj_id=None, message=error, ok=False)
        obj_id = to_global_id("AnnotationLabelType", obj.id)

        labelset.annotation_labels.add(obj)
        ok = True
        message = "SUCCESS"

    except Exception as e:
        logger.exception("CreateLabelForLabelsetMutation failed")
        message = f"Failed to create label for labelset due to error: {e}"

    return payload_cls(obj=obj, obj_id=obj_id, message=message, ok=ok)


def m_create_annotation_label_for_labelset(
    info: strawberry.Info,
    color: Annotated[str | None, strawberry.argument(name="color")] = strawberry.UNSET,
    description: Annotated[
        str | None, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    icon: Annotated[str | None, strawberry.argument(name="icon")] = strawberry.UNSET,
    label_type: Annotated[
        str | None, strawberry.argument(name="labelType")
    ] = strawberry.UNSET,
    labelset_id: Annotated[
        str,
        strawberry.argument(
            name="labelsetId", description="Id of the label that is to be updated."
        ),
    ] = strawberry.UNSET,
    text: Annotated[str | None, strawberry.argument(name="text")] = strawberry.UNSET,
) -> CreateLabelForLabelsetMutation | None:
    kwargs = strip_unset(
        {
            "color": color,
            "description": description,
            "icon": icon,
            "label_type": label_type,
            "labelset_id": labelset_id,
            "text": text,
        }
    )
    return _mutate_CreateLabelForLabelsetMutation(
        CreateLabelForLabelsetMutation, None, info, **kwargs
    )


def _mutate_RemoveLabelsFromLabelsetMutation(
    payload_cls, root, info, label_ids, labelset_id
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/label_mutations.py:370

    Port of RemoveLabelsFromLabelsetMutation.mutate
    """
    # @login_required — inlined (mutate stub takes ``payload_cls`` first).
    require_authenticated(info)
    ok = False

    # Unified IDOR-safe message — see CreateLabelForLabelsetMutation.
    not_found_msg = (
        "Error removing label(s) from labelset: "
        "LabelSet matching query does not exist."
    )

    try:
        labelset_pk = from_global_id(labelset_id)[1]
        label_pks = [int(from_global_id(gid)[1]) for gid in label_ids]
    except Exception:
        logger.warning(
            "RemoveLabelsFromLabelsetMutation: malformed id "
            "(labelset_id=%s, label_ids=%r)",
            labelset_id,
            label_ids,
        )
        return payload_cls(message=not_found_msg, ok=False)

    user = info.context.user
    # Phase D rule (#1658): READ is a precondition for UPDATE.
    labelset = BaseService.get_or_none(
        LabelSet, labelset_pk, user, PermissionTypes.UPDATE
    )
    if labelset is None:
        logger.warning(
            "RemoveLabelsFromLabelsetMutation: labelset not found or "
            "permission denied (labelset_id=%s)",
            labelset_id,
        )
        return payload_cls(message=not_found_msg, ok=False)

    try:
        shown = unscreened_labels(user, labelset).filter(pk__in=label_pks)
        members = set(shown.values_list("pk", flat=True))
        went_without(user, AnnotationLabel, set(label_pks) - members)
        labelset.annotation_labels.remove(*members)
        ok = True
        message = "Success"
    except Exception as e:
        logger.exception("RemoveLabelsFromLabelsetMutation failed")
        message = f"Error removing label(s) from labelset: {e}"

    return payload_cls(message=message, ok=ok)


def m_remove_annotation_labels_from_labelset(
    info: strawberry.Info,
    label_ids: Annotated[
        list[str | None],
        strawberry.argument(
            name="labelIds", description="List of Ids of the labels to be deleted."
        ),
    ] = strawberry.UNSET,
    labelset_id: Annotated[
        str, strawberry.argument(name="labelsetId")
    ] = "Id of the labelset to delete the labels from",
) -> RemoveLabelsFromLabelsetMutation | None:
    kwargs = strip_unset({"label_ids": label_ids, "labelset_id": labelset_id})
    return _mutate_RemoveLabelsFromLabelsetMutation(
        RemoveLabelsFromLabelsetMutation, None, info, **kwargs
    )


MUTATION_FIELDS = {
    "create_labelset": strawberry.field(
        resolver=m_create_labelset, name="createLabelset"
    ),
    "update_labelset": strawberry.field(
        resolver=m_update_labelset, name="updateLabelset"
    ),
    "delete_labelset": strawberry.field(
        resolver=m_delete_labelset, name="deleteLabelset"
    ),
    "create_annotation_label": strawberry.field(
        resolver=m_create_annotation_label, name="createAnnotationLabel"
    ),
    "update_annotation_label": strawberry.field(
        resolver=m_update_annotation_label, name="updateAnnotationLabel"
    ),
    "delete_annotation_label": strawberry.field(
        resolver=m_delete_annotation_label, name="deleteAnnotationLabel"
    ),
    "delete_multiple_annotation_labels": strawberry.field(
        resolver=m_delete_multiple_annotation_labels,
        name="deleteMultipleAnnotationLabels",
    ),
    "create_annotation_label_for_labelset": strawberry.field(
        resolver=m_create_annotation_label_for_labelset,
        name="createAnnotationLabelForLabelset",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "remove_annotation_labels_from_labelset": strawberry.field(
        resolver=m_remove_annotation_labels_from_labelset,
        name="removeAnnotationLabelsFromLabelset",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
}
