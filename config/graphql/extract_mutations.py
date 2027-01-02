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

import logging
from typing import Annotated

import strawberry
from django.conf import settings

from config.graphql._util import strip_unset
from config.graphql.core.auth import require_authenticated
from config.graphql.core.mutations import drf_deletion
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.core.scalars import GenericScalar
from config.graphql.ratelimits import RateLimited
from config.telemetry import record_event
from opencontractserver.documents.models import Document
from opencontractserver.extracts.models import Datacell, Extract
from opencontractserver.extracts.services import ExtractService, MetadataService
from opencontractserver.utils.ids import from_global_id

logger = logging.getLogger(__name__)


@strawberry.type(name="CreateFieldset")
class CreateFieldset:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[FieldsetType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateFieldset", CreateFieldset, model=None)


@strawberry.type(
    name="UpdateFieldset",
    description="Rename / re-describe a fieldset the caller may UPDATE.",
)
class UpdateFieldset:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[FieldsetType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("UpdateFieldset", UpdateFieldset, model=None)


@strawberry.type(name="CreateColumn")
class CreateColumn:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ColumnType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateColumn", CreateColumn, model=None)


@strawberry.type(name="UpdateColumnMutation")
class UpdateColumnMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)
    obj: None | (
        Annotated[ColumnType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("UpdateColumnMutation", UpdateColumnMutation, model=None)


@strawberry.type(name="DeleteColumn")
class DeleteColumn:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    deleted_id: str | None = strawberry.field(name="deletedId", default=None)


register_type("DeleteColumn", DeleteColumn, model=None)


@strawberry.type(
    name="CreateExtract",
    description='Create a new extract. If fieldset_id is provided, attach existing fieldset.\nOtherwise, a new fieldset is created. If no name is provided, fieldset name has\nform "[Extract name] Fieldset"',
)
class CreateExtract:
    ok: bool | None = strawberry.field(name="ok", default=None)
    msg: str | None = strawberry.field(name="msg", default=None)
    obj: None | (
        Annotated[ExtractType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateExtract", CreateExtract, model=None)


@strawberry.type(
    name="CreateExtractIteration",
    description="Fork an existing Extract into a new iteration along a single axis.\n\nThree axes are supported, mirroring the three eval workflows:\n  * ``MODEL`` — same fieldset + same documents, new model_config.\n  * ``DOCUMENT_VERSIONS`` — same fieldset + same model_config, but each\n    document is replaced by the current row in its version tree.\n  * ``FIELDSET`` — clone the fieldset (with optional per-column\n    overrides), keep documents + model_config.\n\nThe new extract has ``parent_extract`` set to the source so the UI can\nwalk the iteration series. If ``auto_start`` is true the standard\n``run_extract`` task is queued exactly as ``StartExtract`` would.",
)
class CreateExtractIteration:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ExtractType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateExtractIteration", CreateExtractIteration, model=None)


@strawberry.type(name="StartExtract")
class StartExtract:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ExtractType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("StartExtract", StartExtract, model=None)


@strawberry.type(name="DeleteExtract")
class DeleteExtract:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteExtract", DeleteExtract, model=None)


@strawberry.type(
    name="UpdateExtractMutation",
    description="Mutation to update an existing Extract object.\n\nSupports updating the name (title), corpus, fieldset, and error fields.\nEnsures proper permission checks are applied.",
)
class UpdateExtractMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ExtractType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("UpdateExtractMutation", UpdateExtractMutation, model=None)


@strawberry.type(name="AddDocumentsToExtract")
class AddDocumentsToExtract:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)
    objs: None | (
        list[
            None
            | (
                Annotated[
                    DocumentType, strawberry.lazy("config.graphql.document_types")
                ]
            )
        ]
    ) = strawberry.field(name="objs", default=None)


register_type("AddDocumentsToExtract", AddDocumentsToExtract, model=None)


@strawberry.type(name="RemoveDocumentsFromExtract")
class RemoveDocumentsFromExtract:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    ids_removed: list[str | None] | None = strawberry.field(
        name="idsRemoved", default=None
    )


register_type("RemoveDocumentsFromExtract", RemoveDocumentsFromExtract, model=None)


@strawberry.type(name="ApproveDatacell")
class ApproveDatacell:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[DatacellType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("ApproveDatacell", ApproveDatacell, model=None)


@strawberry.type(name="RejectDatacell")
class RejectDatacell:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[DatacellType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("RejectDatacell", RejectDatacell, model=None)


@strawberry.type(name="EditDatacell")
class EditDatacell:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[DatacellType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("EditDatacell", EditDatacell, model=None)


@strawberry.type(name="StartDocumentExtract")
class StartDocumentExtract:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ExtractType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("StartDocumentExtract", StartDocumentExtract, model=None)


@strawberry.type(
    name="CreateMetadataColumn", description="Create a metadata column for a corpus."
)
class CreateMetadataColumn:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ColumnType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateMetadataColumn", CreateMetadataColumn, model=None)


@strawberry.type(name="UpdateMetadataColumn", description="Update a metadata column.")
class UpdateMetadataColumn:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[ColumnType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("UpdateMetadataColumn", UpdateMetadataColumn, model=None)


@strawberry.type(
    name="DeleteMetadataColumn",
    description="Delete a manual-entry metadata column definition (values cascade).",
)
class DeleteMetadataColumn:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteMetadataColumn", DeleteMetadataColumn, model=None)


@strawberry.type(
    name="SetMetadataValue",
    description="Set a metadata value for a document.\n\nPermission model:\n- Requires Corpus UPDATE permission + Document READ permission\n- Metadata is a corpus-level feature, so corpus permission controls editing\n- Uses MetadataService for consistent permission checking",
)
class SetMetadataValue:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[DatacellType, strawberry.lazy("config.graphql.extract_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("SetMetadataValue", SetMetadataValue, model=None)


@strawberry.type(
    name="DeleteMetadataValue",
    description="Delete a metadata value for a document.\n\nPermission model:\n- Requires Corpus DELETE permission + Document READ permission\n- Metadata is a corpus-level feature, so corpus permission controls deletion\n- Uses MetadataService for consistent permission checking",
)
class DeleteMetadataValue:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteMetadataValue", DeleteMetadataValue, model=None)


def _mutate_CreateFieldset(payload_cls, root, info, name, description):
    """PORT: config.graphql.extract_mutations.CreateFieldset.mutate

    Port of CreateFieldset.mutate
    """
    # @login_required (graphql_jwt) — inlined because mutate stubs take
    # ``payload_cls`` as their first positional argument, which does not
    # match core.auth's ``(root, info, ...)`` calling convention.
    require_authenticated(info)

    fieldset = ExtractService.create_fieldset(
        info.context.user, name=name, description=description
    )

    record_event(
        "fieldset_created",
        {
            "env": settings.MODE,
            "user_id": info.context.user.id,
        },
    )

    return payload_cls(ok=True, message="SUCCESS!", obj=fieldset)


def m_create_fieldset(
    info: strawberry.Info,
    description: Annotated[
        str, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    name: Annotated[str, strawberry.argument(name="name")] = strawberry.UNSET,
) -> CreateFieldset | None:
    kwargs = strip_unset({"description": description, "name": name})
    return _mutate_CreateFieldset(CreateFieldset, None, info, **kwargs)


def _mutate_UpdateFieldset(payload_cls, root, info, id, name=None, description=None):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:656

    Port of UpdateFieldset.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    # Unified message blocks IDOR enumeration: same response whether the
    # fieldset does not exist or the caller lacks UPDATE permission.
    not_found_msg = "Fieldset not found or you do not have permission to update it."

    try:
        user = info.context.user
        fieldset = ExtractService.editable_fieldset(user, from_global_id(id)[1])
        if fieldset is None:
            return payload_cls(ok=False, message=not_found_msg)

        if name is not None:
            fieldset.name = name
        if description is not None:
            fieldset.description = description
        fieldset.save()

        return payload_cls(ok=True, message="SUCCESS!", obj=fieldset)

    except Exception:
        logger.exception("Error updating fieldset")
        return payload_cls(ok=False, message="Error updating fieldset.")


def m_update_fieldset(
    info: strawberry.Info,
    description: Annotated[
        str | None, strawberry.argument(name="description")
    ] = strawberry.UNSET,
    id: Annotated[strawberry.ID, strawberry.argument(name="id")] = strawberry.UNSET,
    name: Annotated[str | None, strawberry.argument(name="name")] = strawberry.UNSET,
) -> UpdateFieldset | None:
    kwargs = strip_unset({"description": description, "id": id, "name": name})
    return _mutate_UpdateFieldset(UpdateFieldset, None, info, **kwargs)


def _mutate_CreateColumn(
    payload_cls,
    root,
    info,
    name,
    fieldset_id,
    output_type,
    task_name=None,
    extract_is_list=None,
    must_contain_text=None,
    query=None,
    match_text=None,
    limit_to_label=None,
    instructions=None,
):
    """PORT: config.graphql.extract_mutations.CreateColumn.mutate

    Port of CreateColumn.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    if {query, match_text} == {None}:
        raise ValueError("One of `query` or `match_text` must be provided.")

    result = ExtractService.create_column(
        info.context.user,
        from_global_id(fieldset_id)[1],
        name=name,
        query=query,
        match_text=match_text,
        output_type=output_type,
        limit_to_label=limit_to_label,
        instructions=instructions,
        must_contain_text=must_contain_text,
        task_name=task_name,
        extract_is_list=extract_is_list if extract_is_list is not None else False,
    )
    return payload_cls(
        ok=result.ok, message=result.error or "SUCCESS!", obj=result.value
    )


def m_create_column(
    info: strawberry.Info,
    extract_is_list: Annotated[
        bool | None, strawberry.argument(name="extractIsList")
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID, strawberry.argument(name="fieldsetId")
    ] = strawberry.UNSET,
    instructions: Annotated[
        str | None, strawberry.argument(name="instructions")
    ] = strawberry.UNSET,
    limit_to_label: Annotated[
        str | None, strawberry.argument(name="limitToLabel")
    ] = strawberry.UNSET,
    match_text: Annotated[
        str | None, strawberry.argument(name="matchText")
    ] = strawberry.UNSET,
    must_contain_text: Annotated[
        str | None, strawberry.argument(name="mustContainText")
    ] = strawberry.UNSET,
    name: Annotated[str, strawberry.argument(name="name")] = strawberry.UNSET,
    output_type: Annotated[
        str, strawberry.argument(name="outputType")
    ] = strawberry.UNSET,
    query: Annotated[str | None, strawberry.argument(name="query")] = strawberry.UNSET,
    task_name: Annotated[
        str | None, strawberry.argument(name="taskName")
    ] = strawberry.UNSET,
) -> CreateColumn | None:
    kwargs = strip_unset(
        {
            "extract_is_list": extract_is_list,
            "fieldset_id": fieldset_id,
            "instructions": instructions,
            "limit_to_label": limit_to_label,
            "match_text": match_text,
            "must_contain_text": must_contain_text,
            "name": name,
            "output_type": output_type,
            "query": query,
            "task_name": task_name,
        }
    )
    return _mutate_CreateColumn(CreateColumn, None, info, **kwargs)


def _mutate_UpdateColumnMutation(
    payload_cls,
    root,
    info,
    id,
    name=None,
    query=None,
    match_text=None,
    output_type=None,
    limit_to_label=None,
    instructions=None,
    task_name=None,
    extract_is_list=None,
    must_contain_text=None,
    fieldset_id=None,
):
    """PORT: config.graphql.extract_mutations.UpdateColumnMutation.mutate

    Port of UpdateColumnMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    ok = False
    message = ""
    obj = None

    try:
        pk = from_global_id(id)[1]
        obj = ExtractService.editable_column(info.context.user, pk)

        ExtractService.change_column(
            info.context.user,
            obj,
            task_name=task_name,
            name=name,
            query=query,
            match_text=match_text,
            output_type=output_type,
            limit_to_label=limit_to_label,
            instructions=instructions,
            extract_is_list=extract_is_list,
            must_contain_text=must_contain_text,
        )
        message = "SUCCESS!"
        ok = True

    except Exception as e:
        message = f"Failed to update: {e}"

    return payload_cls(ok=ok, message=message, obj=obj)


def m_update_column(
    info: strawberry.Info,
    extract_is_list: Annotated[
        bool | None, strawberry.argument(name="extractIsList")
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID | None, strawberry.argument(name="fieldsetId")
    ] = strawberry.UNSET,
    id: Annotated[strawberry.ID, strawberry.argument(name="id")] = strawberry.UNSET,
    instructions: Annotated[
        str | None, strawberry.argument(name="instructions")
    ] = strawberry.UNSET,
    limit_to_label: Annotated[
        str | None, strawberry.argument(name="limitToLabel")
    ] = strawberry.UNSET,
    match_text: Annotated[
        str | None, strawberry.argument(name="matchText")
    ] = strawberry.UNSET,
    must_contain_text: Annotated[
        str | None, strawberry.argument(name="mustContainText")
    ] = strawberry.UNSET,
    name: Annotated[str | None, strawberry.argument(name="name")] = strawberry.UNSET,
    output_type: Annotated[
        str | None, strawberry.argument(name="outputType")
    ] = strawberry.UNSET,
    query: Annotated[str | None, strawberry.argument(name="query")] = strawberry.UNSET,
    task_name: Annotated[
        str | None, strawberry.argument(name="taskName")
    ] = strawberry.UNSET,
) -> UpdateColumnMutation | None:
    kwargs = strip_unset(
        {
            "extract_is_list": extract_is_list,
            "fieldset_id": fieldset_id,
            "id": id,
            "instructions": instructions,
            "limit_to_label": limit_to_label,
            "match_text": match_text,
            "must_contain_text": must_contain_text,
            "name": name,
            "output_type": output_type,
            "query": query,
            "task_name": task_name,
        }
    )
    return _mutate_UpdateColumnMutation(UpdateColumnMutation, None, info, **kwargs)


def _mutate_DeleteColumn(payload_cls, root, info, id):
    """PORT: config.graphql.extract_mutations.DeleteColumn.mutate

    Port of DeleteColumn.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    result = ExtractService.delete_column(info.context.user, from_global_id(id)[1])
    if not result.ok:
        return payload_cls(ok=False, message=result.error)
    return payload_cls(ok=True, message="STARTED!", deleted_id=id)


def m_delete_column(
    info: strawberry.Info,
    id: Annotated[strawberry.ID, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteColumn | None:
    kwargs = strip_unset({"id": id})
    return _mutate_DeleteColumn(DeleteColumn, None, info, **kwargs)


def _mutate_CreateExtract(
    payload_cls,
    root,
    info,
    name,
    corpus_id=None,
    fieldset_id=None,
    fieldset_name=None,
    fieldset_description=None,
):
    """PORT: config.graphql.extract_mutations.CreateExtract.mutate

    Port of CreateExtract.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    corpus = None
    if corpus_id is not None:
        corpus_pk = from_global_id(corpus_id)[1]
        corpus = ExtractService.corpus_to_run_in(info.context.user, corpus_pk)
        if corpus is None:
            return payload_cls(
                ok=False,
                msg="You don't have permission to create an extract for this corpus.",
                obj=None,
            )

    if fieldset_id is not None:
        fieldset = ExtractService.schema_for(
            info.context.user, from_global_id(fieldset_id)[1], corpus
        )
        if fieldset is None:
            return payload_cls(ok=False, msg=ExtractService.SCHEMA_REFUSED, obj=None)
    else:
        if fieldset_name is None:
            fieldset_name = f"{name} Fieldset"

        fieldset = ExtractService.create_fieldset(
            info.context.user,
            name=fieldset_name,
            description=(
                fieldset_description
                if fieldset_description is not None
                else f"Autogenerated {fieldset_name}"
            ),
        )

    extract = ExtractService.create(
        info.context.user, name=name, corpus=corpus, fieldset=fieldset
    )

    return payload_cls(ok=True, msg="SUCCESS!", obj=extract)


def m_create_extract(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID | None, strawberry.argument(name="corpusId")
    ] = strawberry.UNSET,
    fieldset_description: Annotated[
        str | None, strawberry.argument(name="fieldsetDescription")
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID | None, strawberry.argument(name="fieldsetId")
    ] = strawberry.UNSET,
    fieldset_name: Annotated[
        str | None, strawberry.argument(name="fieldsetName")
    ] = strawberry.UNSET,
    name: Annotated[str, strawberry.argument(name="name")] = strawberry.UNSET,
) -> CreateExtract | None:
    kwargs = strip_unset(
        {
            "corpus_id": corpus_id,
            "fieldset_description": fieldset_description,
            "fieldset_id": fieldset_id,
            "fieldset_name": fieldset_name,
            "name": name,
        }
    )
    return _mutate_CreateExtract(CreateExtract, None, info, **kwargs)


def _by_column_pk(overrides):
    """``overrides`` by the primary key of a column. A bad ID is left out: the iteration
    should still proceed with a plain copy of that column."""
    if not isinstance(overrides, dict):
        return overrides
    by_pk = {}
    for global_id, changes in overrides.items():
        try:
            by_pk[int(from_global_id(global_id)[1])] = changes
        except ValueError:
            continue
    return by_pk


def _mutate_CreateExtractIteration(
    payload_cls,
    root,
    info,
    source_extract_id,
    axis,
    name=None,
    model_config=None,
    column_overrides=None,
    auto_start=False,
):
    """PORT: config.graphql.extract_mutations.CreateExtractIteration.mutate

    Port of CreateExtractIteration.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    user = info.context.user

    result = ExtractService.iterate(
        user,
        from_global_id(source_extract_id)[1],
        axis,
        name=name,
        model_config=model_config,
        column_overrides=_by_column_pk(column_overrides),
        start=bool(auto_start),
    )
    if not result.ok:
        return payload_cls(ok=False, message=result.error)

    record_event(
        "extract_iteration_created",
        {
            "env": settings.MODE,
            "user_id": user.id,
            "axis": axis,
            "auto_start": bool(auto_start),
        },
    )

    return payload_cls(ok=True, message="Iteration created.", obj=result.value)


def m_create_extract_iteration(
    info: strawberry.Info,
    auto_start: Annotated[
        bool | None,
        strawberry.argument(
            name="autoStart",
            description="If true, queue run_extract for the new iteration.",
        ),
    ] = strawberry.UNSET,
    axis: Annotated[
        str,
        strawberry.argument(
            name="axis", description="One of MODEL | DOCUMENT_VERSIONS | FIELDSET"
        ),
    ] = strawberry.UNSET,
    column_overrides: Annotated[
        GenericScalar | None,
        strawberry.argument(
            name="columnOverrides",
            description="FIELDSET-axis only: { '<column global id>': { 'query': '...', 'instructions': '...', ... } }.",
        ),
    ] = strawberry.UNSET,
    model_config: Annotated[
        GenericScalar | None,
        strawberry.argument(
            name="modelConfig",
            description="Run-time model config to capture on the new iteration. If omitted, parent's config is reused.",
        ),
    ] = strawberry.UNSET,
    name: Annotated[
        str | None,
        strawberry.argument(
            name="name",
            description="Optional name for the new iteration; defaults to '<source name> (iteration N)'.",
        ),
    ] = strawberry.UNSET,
    source_extract_id: Annotated[
        strawberry.ID, strawberry.argument(name="sourceExtractId")
    ] = strawberry.UNSET,
) -> CreateExtractIteration | None:
    kwargs = strip_unset(
        {
            "auto_start": auto_start,
            "axis": axis,
            "column_overrides": column_overrides,
            "model_config": model_config,
            "name": name,
            "source_extract_id": source_extract_id,
        }
    )
    return _mutate_CreateExtractIteration(CreateExtractIteration, None, info, **kwargs)


def _mutate_StartExtract(payload_cls, root, info, extract_id):
    """PORT: config.graphql.extract_mutations.StartExtract.mutate

    Port of StartExtract.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    extract = ExtractService.start(info.context.user, from_global_id(extract_id)[1])
    if extract is None:
        return payload_cls(
            ok=False, message="Extract not found or access denied.", obj=None
        )

    record_event(
        "extract_started",
        {
            "env": settings.MODE,
            "user_id": info.context.user.id,
        },
    )

    return payload_cls(ok=True, message="STARTED!", obj=extract)


def m_start_extract(
    info: strawberry.Info,
    extract_id: Annotated[
        strawberry.ID, strawberry.argument(name="extractId")
    ] = strawberry.UNSET,
) -> StartExtract | None:
    kwargs = strip_unset({"extract_id": extract_id})
    return _mutate_StartExtract(StartExtract, None, info, **kwargs)


def m_delete_extract(
    info: strawberry.Info,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteExtract | None:
    kwargs = strip_unset({"id": id})
    return drf_deletion(
        payload_cls=DeleteExtract,
        model=Extract,
        lookup_field="id",
        root=None,
        info=info,
        kwargs=kwargs,
    )


def _mutate_UpdateExtractMutation(
    payload_cls,
    root,
    info,
    id,
    title=None,
    corpus_id=None,
    fieldset_id=None,
    error=None,
):
    """PORT: config.graphql.extract_mutations.UpdateExtractMutation.mutate

    Port of UpdateExtractMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    result = ExtractService.update(
        info.context.user,
        from_global_id(id)[1],
        name=title,
        error=error,
        corpus_pk=None if corpus_id is None else from_global_id(corpus_id)[1],
        fieldset_pk=None if fieldset_id is None else from_global_id(fieldset_id)[1],
    )
    return payload_cls(
        ok=result.ok,
        message=result.error or "Extract updated successfully.",
        obj=result.value,
    )


def m_update_extract(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="corpusId",
            description="ID of the Corpus to associate with the Extract.",
        ),
    ] = strawberry.UNSET,
    error: Annotated[
        str | None,
        strawberry.argument(
            name="error", description="Error message to update on the Extract."
        ),
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="fieldsetId",
            description="ID of the Fieldset to associate with the Extract.",
        ),
    ] = strawberry.UNSET,
    id: Annotated[
        strawberry.ID,
        strawberry.argument(name="id", description="ID of the Extract to update."),
    ] = strawberry.UNSET,
    title: Annotated[
        str | None,
        strawberry.argument(name="title", description="New title for the Extract."),
    ] = strawberry.UNSET,
) -> UpdateExtractMutation | None:
    kwargs = strip_unset(
        {
            "corpus_id": corpus_id,
            "error": error,
            "fieldset_id": fieldset_id,
            "id": id,
            "title": title,
        }
    )
    return _mutate_UpdateExtractMutation(UpdateExtractMutation, None, info, **kwargs)


def _mutate_AddDocumentsToExtract(payload_cls, root, info, extract_id, document_ids):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:1121

    Port of AddDocumentsToExtract.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    ok = False
    doc_objs: list[Document] = []

    try:
        doc_pks = [from_global_id(document_id)[1] for document_id in document_ids]
        doc_objs = ExtractService.add_documents(
            info.context.user, from_global_id(extract_id)[1], doc_pks
        )
        ok = True
        skipped = len(set(doc_pks)) - len(doc_objs)
        message = (
            f"Added {len(doc_objs)} document(s); skipped {skipped} that are not "
            "in this extract's corpus or that you cannot access."
            if skipped
            else "Success"
        )

    except Exception as e:
        message = f"Error assigning docs to corpus: {e}"

    return payload_cls(message=message, ok=ok, objs=doc_objs)


def m_add_docs_to_extract(
    info: strawberry.Info,
    document_ids: Annotated[
        list[strawberry.ID | None],
        strawberry.argument(
            name="documentIds",
            description="List of ids of the documents to add to extract.",
        ),
    ] = strawberry.UNSET,
    extract_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="extractId", description="Id of corpus to add docs to."
        ),
    ] = strawberry.UNSET,
) -> AddDocumentsToExtract | None:
    kwargs = strip_unset({"document_ids": document_ids, "extract_id": extract_id})
    return _mutate_AddDocumentsToExtract(AddDocumentsToExtract, None, info, **kwargs)


def _mutate_RemoveDocumentsFromExtract(
    payload_cls, root, info, extract_id, document_ids_to_remove
):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:1175

    Port of RemoveDocumentsFromExtract.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    try:
        requested = {int(from_global_id(gid)[1]): gid for gid in document_ids_to_remove}
        documents = ExtractService.remove_documents(
            info.context.user, from_global_id(extract_id)[1], requested
        )
        return payload_cls(
            ok=True,
            message="Success",
            ids_removed=[requested[doc.pk] for doc in documents],
        )
    except (PermissionError, ValueError, TypeError, OverflowError):
        return payload_cls(
            ok=False, message="Extract or documents unavailable.", ids_removed=[]
        )


def m_remove_docs_from_extract(
    info: strawberry.Info,
    document_ids_to_remove: Annotated[
        list[strawberry.ID | None],
        strawberry.argument(
            name="documentIdsToRemove",
            description="List of ids of the docs to remove from extract.",
        ),
    ] = strawberry.UNSET,
    extract_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="extractId", description="ID of extract to remove documents from."
        ),
    ] = strawberry.UNSET,
) -> RemoveDocumentsFromExtract | None:
    kwargs = strip_unset(
        {"document_ids_to_remove": document_ids_to_remove, "extract_id": extract_id}
    )
    return _mutate_RemoveDocumentsFromExtract(
        RemoveDocumentsFromExtract, None, info, **kwargs
    )


def _mutate_ApproveDatacell(payload_cls, root, info, datacell_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:87

    Port of ApproveDatacell.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    ok = True
    obj = None
    message = "SUCCESS!"

    try:
        pk = from_global_id(datacell_id)[1]
        obj = ExtractService.editable_datacell(info.context.user, pk)
        obj.approved_by = info.context.user
        obj.rejected_by = None
        obj.save(update_fields=["approved_by", "rejected_by", "modified"])

    except Datacell.DoesNotExist:
        ok = False
        message = "Datacell not found."
    except Exception:
        # Don't leak ORM/constraint text to the caller; log server-side.
        # logger.exception() captures the traceback automatically.
        logger.exception("Error approving datacell")
        ok = False
        message = "Failed to approve datacell."

    return payload_cls(ok=ok, obj=obj, message=message)


def m_approve_datacell(
    info: strawberry.Info,
    datacell_id: Annotated[
        str, strawberry.argument(name="datacellId")
    ] = strawberry.UNSET,
) -> ApproveDatacell | None:
    kwargs = strip_unset({"datacell_id": datacell_id})
    return _mutate_ApproveDatacell(ApproveDatacell, None, info, **kwargs)


def _mutate_RejectDatacell(payload_cls, root, info, datacell_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:125

    Port of RejectDatacell.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    ok = True
    obj = None
    message = "SUCCESS!"

    try:
        pk = from_global_id(datacell_id)[1]
        obj = ExtractService.editable_datacell(info.context.user, pk)
        obj.rejected_by = info.context.user
        obj.approved_by = None
        obj.save(update_fields=["approved_by", "rejected_by", "modified"])

    except Datacell.DoesNotExist:
        ok = False
        message = "Datacell not found."
    except Exception:
        logger.exception("Error rejecting datacell")
        ok = False
        message = "Failed to reject datacell."

    return payload_cls(ok=ok, obj=obj, message=message)


def m_reject_datacell(
    info: strawberry.Info,
    datacell_id: Annotated[
        str, strawberry.argument(name="datacellId")
    ] = strawberry.UNSET,
) -> RejectDatacell | None:
    kwargs = strip_unset({"datacell_id": datacell_id})
    return _mutate_RejectDatacell(RejectDatacell, None, info, **kwargs)


def _mutate_EditDatacell(payload_cls, root, info, datacell_id, edited_data):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:162

    Port of EditDatacell.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    ok = True
    obj = None
    message = "SUCCESS!"

    try:
        pk = from_global_id(datacell_id)[1]
        obj = ExtractService.editable_datacell(info.context.user, pk)
        obj.corrected_data = edited_data
        obj.save(update_fields=["corrected_data", "modified"])

    except Datacell.DoesNotExist:
        ok = False
        message = "Datacell not found."
    except Exception:
        logger.exception("Error editing datacell")
        ok = False
        message = "Failed to edit datacell."

    return payload_cls(ok=ok, obj=obj, message=message)


def m_edit_datacell(
    info: strawberry.Info,
    datacell_id: Annotated[
        str, strawberry.argument(name="datacellId")
    ] = strawberry.UNSET,
    edited_data: Annotated[
        GenericScalar, strawberry.argument(name="editedData")
    ] = strawberry.UNSET,
) -> EditDatacell | None:
    kwargs = strip_unset({"datacell_id": datacell_id, "edited_data": edited_data})
    return _mutate_EditDatacell(EditDatacell, None, info, **kwargs)


def _mutate_StartDocumentExtract(
    payload_cls, root, info, document_id, fieldset_id, corpus_id=None
):
    """PORT: config.graphql.extract_mutations.StartDocumentExtract.mutate

    Port of StartDocumentExtract.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    extract, _error = ExtractService.start_for_document(
        info.context.user,
        from_global_id(document_id)[1],
        from_global_id(fieldset_id)[1],
        from_global_id(corpus_id)[1] if corpus_id else None,
    )
    if extract is None:  # The same answer, whichever of them it was.
        return payload_cls(ok=False, message="Resource not found", obj=None)

    return payload_cls(ok=True, message="STARTED!", obj=extract)


def m_start_extract_for_doc(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID | None, strawberry.argument(name="corpusId")
    ] = strawberry.UNSET,
    document_id: Annotated[
        strawberry.ID, strawberry.argument(name="documentId")
    ] = strawberry.UNSET,
    fieldset_id: Annotated[
        strawberry.ID, strawberry.argument(name="fieldsetId")
    ] = strawberry.UNSET,
) -> StartDocumentExtract | None:
    kwargs = strip_unset(
        {"corpus_id": corpus_id, "document_id": document_id, "fieldset_id": fieldset_id}
    )
    return _mutate_StartDocumentExtract(StartDocumentExtract, None, info, **kwargs)


def _mutate_CreateMetadataColumn(
    payload_cls,
    root,
    info,
    corpus_id,
    name,
    data_type,
    validation_config=None,
    default_value=None,
    help_text=None,
    display_order=0,
):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:206

    Port of CreateMetadataColumn.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    try:
        result = MetadataService.create_column(
            info.context.user,
            from_global_id(corpus_id)[1],
            name=name,
            data_type=data_type,
            validation_config=validation_config,
            default_value=default_value,
            help_text=help_text,
            display_order=display_order,
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Metadata field created successfully",
            obj=result.value,
        )

    except Exception:
        # Don't surface ORM/constraint text — log and return a generic
        # message.
        logger.exception("Error creating metadata field")
        return payload_cls(ok=False, message="Error creating metadata field.")


def m_create_metadata_column(
    info: strawberry.Info,
    corpus_id: Annotated[
        strawberry.ID,
        strawberry.argument(name="corpusId", description="ID of the corpus"),
    ] = strawberry.UNSET,
    data_type: Annotated[
        str, strawberry.argument(name="dataType", description="Data type of the field")
    ] = strawberry.UNSET,
    default_value: Annotated[
        GenericScalar | None,
        strawberry.argument(name="defaultValue", description="Default value"),
    ] = strawberry.UNSET,
    display_order: Annotated[
        int | None,
        strawberry.argument(name="displayOrder", description="Display order"),
    ] = strawberry.UNSET,
    help_text: Annotated[
        str | None,
        strawberry.argument(name="helpText", description="Help text for the field"),
    ] = strawberry.UNSET,
    name: Annotated[
        str, strawberry.argument(name="name", description="Name of the metadata field")
    ] = strawberry.UNSET,
    validation_config: Annotated[
        GenericScalar | None,
        strawberry.argument(
            name="validationConfig", description="Validation configuration"
        ),
    ] = strawberry.UNSET,
) -> CreateMetadataColumn | None:
    kwargs = strip_unset(
        {
            "corpus_id": corpus_id,
            "data_type": data_type,
            "default_value": default_value,
            "display_order": display_order,
            "help_text": help_text,
            "name": name,
            "validation_config": validation_config,
        }
    )
    return _mutate_CreateMetadataColumn(CreateMetadataColumn, None, info, **kwargs)


def _mutate_UpdateMetadataColumn(payload_cls, root, info, column_id, **kwargs):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:336

    Port of UpdateMetadataColumn.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    try:
        result = MetadataService.update_column(
            info.context.user, from_global_id(column_id)[1], **kwargs
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Metadata field updated successfully",
            obj=result.value,
        )

    except Exception:
        logger.exception("Error updating metadata field")
        return payload_cls(ok=False, message="Error updating metadata field.")


def m_update_metadata_column(
    info: strawberry.Info,
    column_id: Annotated[
        strawberry.ID, strawberry.argument(name="columnId")
    ] = strawberry.UNSET,
    default_value: Annotated[
        GenericScalar | None, strawberry.argument(name="defaultValue")
    ] = strawberry.UNSET,
    display_order: Annotated[
        int | None, strawberry.argument(name="displayOrder")
    ] = strawberry.UNSET,
    help_text: Annotated[
        str | None, strawberry.argument(name="helpText")
    ] = strawberry.UNSET,
    name: Annotated[str | None, strawberry.argument(name="name")] = strawberry.UNSET,
    validation_config: Annotated[
        GenericScalar | None, strawberry.argument(name="validationConfig")
    ] = strawberry.UNSET,
) -> UpdateMetadataColumn | None:
    kwargs = strip_unset(
        {
            "column_id": column_id,
            "default_value": default_value,
            "display_order": display_order,
            "help_text": help_text,
            "name": name,
            "validation_config": validation_config,
        }
    )
    return _mutate_UpdateMetadataColumn(UpdateMetadataColumn, None, info, **kwargs)


def _mutate_DeleteMetadataColumn(payload_cls, root, info, column_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:409

    Port of DeleteMetadataColumn.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    try:
        result = MetadataService.delete_column(
            info.context.user, from_global_id(column_id)[1]
        )
        return payload_cls(
            ok=result.ok, message=result.error or "Metadata field deleted successfully"
        )

    except Exception:
        logger.exception("Error deleting metadata field")
        return payload_cls(ok=False, message="Error deleting metadata field.")


def m_delete_metadata_column(
    info: strawberry.Info,
    column_id: Annotated[
        strawberry.ID, strawberry.argument(name="columnId")
    ] = strawberry.UNSET,
) -> DeleteMetadataColumn | None:
    kwargs = strip_unset({"column_id": column_id})
    return _mutate_DeleteMetadataColumn(DeleteMetadataColumn, None, info, **kwargs)


def _mutate_SetMetadataValue(
    payload_cls, root, info, document_id, corpus_id, column_id, value
):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:477

    Port of SetMetadataValue.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    try:
        result = MetadataService.set_document_value(
            info.context.user,
            int(from_global_id(document_id)[1]),
            int(from_global_id(corpus_id)[1]),
            int(from_global_id(column_id)[1]),
            value,
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Metadata value set successfully",
            obj=result.value,
        )

    except Exception as e:
        return payload_cls(ok=False, message=f"Error setting metadata value: {str(e)}")


def m_set_metadata_value(
    info: strawberry.Info,
    column_id: Annotated[
        strawberry.ID, strawberry.argument(name="columnId")
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        strawberry.ID, strawberry.argument(name="corpusId")
    ] = strawberry.UNSET,
    document_id: Annotated[
        strawberry.ID, strawberry.argument(name="documentId")
    ] = strawberry.UNSET,
    value: Annotated[
        GenericScalar, strawberry.argument(name="value")
    ] = strawberry.UNSET,
) -> SetMetadataValue | None:
    kwargs = strip_unset(
        {
            "column_id": column_id,
            "corpus_id": corpus_id,
            "document_id": document_id,
            "value": value,
        }
    )
    return _mutate_SetMetadataValue(SetMetadataValue, None, info, **kwargs)


def _mutate_DeleteMetadataValue(
    payload_cls, root, info, document_id, corpus_id, column_id
):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:562

    Port of DeleteMetadataValue.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateFieldset.
    require_authenticated(info)

    try:
        result = MetadataService.delete_document_value(
            info.context.user,
            int(from_global_id(document_id)[1]),
            int(from_global_id(corpus_id)[1]),
            int(from_global_id(column_id)[1]),
        )
        return payload_cls(
            ok=result.ok, message=result.error or "Metadata value deleted successfully"
        )

    except Exception as e:
        return payload_cls(ok=False, message=f"Error deleting metadata value: {str(e)}")


def m_delete_metadata_value(
    info: strawberry.Info,
    column_id: Annotated[
        strawberry.ID, strawberry.argument(name="columnId")
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        strawberry.ID, strawberry.argument(name="corpusId")
    ] = strawberry.UNSET,
    document_id: Annotated[
        strawberry.ID, strawberry.argument(name="documentId")
    ] = strawberry.UNSET,
) -> DeleteMetadataValue | None:
    kwargs = strip_unset(
        {"column_id": column_id, "corpus_id": corpus_id, "document_id": document_id}
    )
    return _mutate_DeleteMetadataValue(DeleteMetadataValue, None, info, **kwargs)


MUTATION_FIELDS = {
    "create_fieldset": strawberry.field(
        resolver=m_create_fieldset,
        name="createFieldset",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "update_fieldset": strawberry.field(
        resolver=m_update_fieldset,
        name="updateFieldset",
        description="Rename / re-describe a fieldset the caller may UPDATE.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "create_column": strawberry.field(
        resolver=m_create_column,
        name="createColumn",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
    "update_column": strawberry.field(
        resolver=m_update_column,
        name="updateColumn",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_column": strawberry.field(
        resolver=m_delete_column,
        name="deleteColumn",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "create_extract": strawberry.field(
        resolver=m_create_extract,
        name="createExtract",
        description='Create a new extract. If fieldset_id is provided, attach existing fieldset.\nOtherwise, a new fieldset is created. If no name is provided, fieldset name has\nform "[Extract name] Fieldset"',
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "create_extract_iteration": strawberry.field(
        resolver=m_create_extract_iteration,
        name="createExtractIteration",
        description="Fork an existing Extract into a new iteration along a single axis.\n\nThree axes are supported, mirroring the three eval workflows:\n  * ``MODEL`` — same fieldset + same documents, new model_config.\n  * ``DOCUMENT_VERSIONS`` — same fieldset + same model_config, but each\n    document is replaced by the current row in its version tree.\n  * ``FIELDSET`` — clone the fieldset (with optional per-column\n    overrides), keep documents + model_config.\n\nThe new extract has ``parent_extract`` set to the source so the UI can\nwalk the iteration series. If ``auto_start`` is true the standard\n``run_extract`` task is queued exactly as ``StartExtract`` would.",
        extensions=[RateLimited("AI_EXTRACT")],
    ),
    "start_extract": strawberry.field(
        resolver=m_start_extract,
        name="startExtract",
        extensions=[RateLimited("AI_EXTRACT")],
    ),
    "delete_extract": strawberry.field(resolver=m_delete_extract, name="deleteExtract"),
    "update_extract": strawberry.field(
        resolver=m_update_extract,
        name="updateExtract",
        description="Mutation to update an existing Extract object.\n\nSupports updating the name (title), corpus, fieldset, and error fields.\nEnsures proper permission checks are applied.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "add_docs_to_extract": strawberry.field(
        resolver=m_add_docs_to_extract,
        name="addDocsToExtract",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "remove_docs_from_extract": strawberry.field(
        resolver=m_remove_docs_from_extract,
        name="removeDocsFromExtract",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "approve_datacell": strawberry.field(
        resolver=m_approve_datacell,
        name="approveDatacell",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
    "reject_datacell": strawberry.field(
        resolver=m_reject_datacell,
        name="rejectDatacell",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
    "edit_datacell": strawberry.field(
        resolver=m_edit_datacell,
        name="editDatacell",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
    "start_extract_for_doc": strawberry.field(
        resolver=m_start_extract_for_doc,
        name="startExtractForDoc",
        extensions=[RateLimited("AI_EXTRACT")],
    ),
    "create_metadata_column": strawberry.field(
        resolver=m_create_metadata_column,
        name="createMetadataColumn",
        description="Create a metadata column for a corpus.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "update_metadata_column": strawberry.field(
        resolver=m_update_metadata_column,
        name="updateMetadataColumn",
        description="Update a metadata column.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_metadata_column": strawberry.field(
        resolver=m_delete_metadata_column,
        name="deleteMetadataColumn",
        description="Delete a manual-entry metadata column definition (values cascade).",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "set_metadata_value": strawberry.field(
        resolver=m_set_metadata_value,
        name="setMetadataValue",
        description="Set a metadata value for a document.\n\nPermission model:\n- Requires Corpus UPDATE permission + Document READ permission\n- Metadata is a corpus-level feature, so corpus permission controls editing\n- Uses MetadataService for consistent permission checking",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
    "delete_metadata_value": strawberry.field(
        resolver=m_delete_metadata_value,
        name="deleteMetadataValue",
        description="Delete a metadata value for a document.\n\nPermission model:\n- Requires Corpus DELETE permission + Document READ permission\n- Metadata is a corpus-level feature, so corpus permission controls deletion\n- Uses MetadataService for consistent permission checking",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
}
