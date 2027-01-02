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

from config.graphql._util import strip_unset
from config.graphql.core.auth import login_required
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.core.scalars import GenericScalar
from config.graphql.ratelimits import RateLimited
from opencontractserver.documents.services import DocumentRelationshipService
from opencontractserver.utils.ids import from_global_id

logger = logging.getLogger(__name__)


@strawberry.type(
    name="CreateDocumentRelationship",
    description="Create a new relationship between two documents in the same corpus.\n\nPermission requirements:\n- User must have CREATE permission on BOTH source and target documents\n- User must have CREATE permission on the corpus\n\nValidation:\n- Both documents must be in the specified corpus\n- For RELATIONSHIP type: annotation_label_id is required\n- For NOTES type: annotation_label_id is optional",
)
class CreateDocumentRelationship:
    ok: bool | None = strawberry.field(name="ok", default=None)
    document_relationship: None | (
        Annotated[
            DocumentRelationshipType, strawberry.lazy("config.graphql.document_types")
        ]
    ) = strawberry.field(name="documentRelationship", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("CreateDocumentRelationship", CreateDocumentRelationship, model=None)


@strawberry.type(
    name="UpdateDocumentRelationship",
    description="Update an existing document relationship.\n\nPermission requirements:\n- User must have UPDATE permission on the document relationship\n- OR UPDATE permission on BOTH source and target documents\n\nUpdatable fields:\n- relationship_type (with validation for annotation_label requirement)\n- annotation_label_id\n- data (JSON payload)\n- corpus_id",
)
class UpdateDocumentRelationship:
    ok: bool | None = strawberry.field(name="ok", default=None)
    document_relationship: None | (
        Annotated[
            DocumentRelationshipType, strawberry.lazy("config.graphql.document_types")
        ]
    ) = strawberry.field(name="documentRelationship", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("UpdateDocumentRelationship", UpdateDocumentRelationship, model=None)


@strawberry.type(
    name="DeleteDocumentRelationship",
    description="Delete a document relationship.\n\nPermission requirements:\n- User must have DELETE permission on the document relationship\n- OR DELETE permission on BOTH source and target documents",
)
class DeleteDocumentRelationship:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteDocumentRelationship", DeleteDocumentRelationship, model=None)


@strawberry.type(
    name="DeleteDocumentRelationships",
    description="Delete multiple document relationships at once.\n\nPermission requirements:\n- User must have DELETE permission on each document relationship",
)
class DeleteDocumentRelationships:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    deleted_count: int | None = strawberry.field(name="deletedCount", default=None)


register_type("DeleteDocumentRelationships", DeleteDocumentRelationships, model=None)


def _pk(global_id: str | None) -> str | None:
    """``None`` for an empty ID, and not for one that is malformed."""
    return from_global_id(global_id)[1] if global_id else None


def _mutate_CreateDocumentRelationship(payload_cls, root, info, **kwargs):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:66

    Port of CreateDocumentRelationship.mutate
    """

    # Decorator applied to an inner function because mutate stubs take
    # ``payload_cls`` as their first positional argument, which does not match
    # the ``(root, info, ...)`` calling convention the decorators expect.
    @login_required
    def mutate(
        root,
        info,
        source_document_id,
        target_document_id,
        relationship_type,
        corpus_id,
        annotation_label_id=None,
        data=None,
    ) -> CreateDocumentRelationship:
        try:
            relationship, error = DocumentRelationshipService.create(
                info.context.user,
                source_pk=from_global_id(source_document_id)[1],
                target_pk=from_global_id(target_document_id)[1],
                corpus_pk=from_global_id(corpus_id)[1],
                relationship_type=relationship_type,
                label_pk=_pk(annotation_label_id),
                data=data,
            )
            return CreateDocumentRelationship(
                ok=not error,
                document_relationship=relationship,
                message=error or "Document relationship created successfully",
            )

        except Exception as e:
            logger.error(f"Error creating document relationship: {e}")
            return CreateDocumentRelationship(
                ok=False,
                document_relationship=None,
                message=f"Error creating document relationship: {str(e)}",
            )

    return mutate(root, info, **kwargs)


def m_create_document_relationship(
    info: strawberry.Info,
    annotation_label_id: Annotated[
        str | None,
        strawberry.argument(
            name="annotationLabelId",
            description="ID of the annotation label (required for RELATIONSHIP type)",
        ),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId",
            description="ID of the corpus (both documents must be in this corpus)",
        ),
    ] = strawberry.UNSET,
    data: Annotated[
        GenericScalar | None,
        strawberry.argument(
            name="data", description="JSON data payload (e.g., for notes content)"
        ),
    ] = strawberry.UNSET,
    relationship_type: Annotated[
        str,
        strawberry.argument(
            name="relationshipType",
            description="Type of relationship: 'RELATIONSHIP' or 'NOTES'",
        ),
    ] = strawberry.UNSET,
    source_document_id: Annotated[
        str,
        strawberry.argument(
            name="sourceDocumentId", description="ID of the source document"
        ),
    ] = strawberry.UNSET,
    target_document_id: Annotated[
        str,
        strawberry.argument(
            name="targetDocumentId", description="ID of the target document"
        ),
    ] = strawberry.UNSET,
) -> CreateDocumentRelationship | None:
    kwargs = strip_unset(
        {
            "annotation_label_id": annotation_label_id,
            "corpus_id": corpus_id,
            "data": data,
            "relationship_type": relationship_type,
            "source_document_id": source_document_id,
            "target_document_id": target_document_id,
        }
    )
    return _mutate_CreateDocumentRelationship(
        CreateDocumentRelationship, None, info, **kwargs
    )


def _mutate_UpdateDocumentRelationship(payload_cls, root, info, **kwargs):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:249

    Port of UpdateDocumentRelationship.mutate
    """

    # Decorator applied to an inner function — see _mutate_CreateDocumentRelationship.
    @login_required
    def mutate(
        root,
        info,
        document_relationship_id,
        relationship_type=None,
        annotation_label_id=None,
        corpus_id=None,
        data=None,
    ) -> UpdateDocumentRelationship:
        try:
            # An empty ID takes the label off. One that is left out changes nothing.
            given = {"label_pk": annotation_label_id, "corpus_pk": corpus_id}
            relationship, error = DocumentRelationshipService.update(
                info.context.user,
                int(from_global_id(document_relationship_id)[1]),
                relationship_type=relationship_type,
                data=data,
                **{name: _pk(each) for name, each in given.items() if each is not None},
            )
            return UpdateDocumentRelationship(
                ok=not error,
                document_relationship=relationship,
                message=error or "Document relationship updated successfully",
            )

        except Exception as e:
            logger.error(f"Error updating document relationship: {e}")
            return UpdateDocumentRelationship(
                ok=False,
                document_relationship=None,
                message=f"Error updating document relationship: {str(e)}",
            )

    return mutate(root, info, **kwargs)


def m_update_document_relationship(
    info: strawberry.Info,
    annotation_label_id: Annotated[
        str | None,
        strawberry.argument(
            name="annotationLabelId", description="New annotation label ID"
        ),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        str | None, strawberry.argument(name="corpusId", description="New corpus ID")
    ] = strawberry.UNSET,
    data: Annotated[
        GenericScalar | None,
        strawberry.argument(name="data", description="Updated JSON data payload"),
    ] = strawberry.UNSET,
    document_relationship_id: Annotated[
        str,
        strawberry.argument(
            name="documentRelationshipId",
            description="ID of the document relationship to update",
        ),
    ] = strawberry.UNSET,
    relationship_type: Annotated[
        str | None,
        strawberry.argument(
            name="relationshipType",
            description="New relationship type: 'RELATIONSHIP' or 'NOTES'",
        ),
    ] = strawberry.UNSET,
) -> UpdateDocumentRelationship | None:
    kwargs = strip_unset(
        {
            "annotation_label_id": annotation_label_id,
            "corpus_id": corpus_id,
            "data": data,
            "document_relationship_id": document_relationship_id,
            "relationship_type": relationship_type,
        }
    )
    return _mutate_UpdateDocumentRelationship(
        UpdateDocumentRelationship, None, info, **kwargs
    )


def _mutate_DeleteDocumentRelationship(payload_cls, root, info, **kwargs):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:423

    Port of DeleteDocumentRelationship.mutate
    """

    # Decorator applied to an inner function — see _mutate_CreateDocumentRelationship.
    @login_required
    def mutate(root, info, document_relationship_id) -> DeleteDocumentRelationship:
        try:
            result = DocumentRelationshipService.delete(
                info.context.user, int(from_global_id(document_relationship_id)[1])
            )
            return DeleteDocumentRelationship(
                ok=result.ok,
                message=result.error or "Document relationship deleted successfully",
            )

        except Exception as e:
            logger.error(f"Error deleting document relationship: {e}")
            return DeleteDocumentRelationship(
                ok=False, message=f"Error deleting document relationship: {str(e)}"
            )

    return mutate(root, info, **kwargs)


def m_delete_document_relationship(
    info: strawberry.Info,
    document_relationship_id: Annotated[
        str,
        strawberry.argument(
            name="documentRelationshipId",
            description="ID of the document relationship to delete",
        ),
    ] = strawberry.UNSET,
) -> DeleteDocumentRelationship | None:
    kwargs = strip_unset({"document_relationship_id": document_relationship_id})
    return _mutate_DeleteDocumentRelationship(
        DeleteDocumentRelationship, None, info, **kwargs
    )


def _mutate_DeleteDocumentRelationships(payload_cls, root, info, **kwargs):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:486

    Port of DeleteDocumentRelationships.mutate
    """

    # Decorator applied to an inner function — see _mutate_CreateDocumentRelationship.
    @login_required
    def mutate(root, info, document_relationship_ids) -> DeleteDocumentRelationships:
        try:
            count, error = DocumentRelationshipService.delete_all(
                info.context.user,
                [int(from_global_id(gid)[1]) for gid in document_relationship_ids],
            )
            return DeleteDocumentRelationships(
                ok=not error,
                message=error
                or f"Successfully deleted {count} document relationship(s)",
                deleted_count=count or 0,
            )

        except Exception as e:
            logger.error(f"Error deleting document relationships: {e}")
            return DeleteDocumentRelationships(
                ok=False,
                message=f"Error deleting document relationships: {str(e)}",
                deleted_count=0,
            )

    return mutate(root, info, **kwargs)


def m_delete_document_relationships(
    info: strawberry.Info,
    document_relationship_ids: Annotated[
        list[str | None],
        strawberry.argument(
            name="documentRelationshipIds",
            description="List of document relationship IDs to delete",
        ),
    ] = strawberry.UNSET,
) -> DeleteDocumentRelationships | None:
    kwargs = strip_unset({"document_relationship_ids": document_relationship_ids})
    return _mutate_DeleteDocumentRelationships(
        DeleteDocumentRelationships, None, info, **kwargs
    )


MUTATION_FIELDS = {
    "create_document_relationship": strawberry.field(
        resolver=m_create_document_relationship,
        name="createDocumentRelationship",
        description="Create a new relationship between two documents in the same corpus.\n\nPermission requirements:\n- User must have CREATE permission on BOTH source and target documents\n- User must have CREATE permission on the corpus\n\nValidation:\n- Both documents must be in the specified corpus\n- For RELATIONSHIP type: annotation_label_id is required\n- For NOTES type: annotation_label_id is optional",
        extensions=[RateLimited("WRITE_SERIES")],
    ),
    "update_document_relationship": strawberry.field(
        resolver=m_update_document_relationship,
        name="updateDocumentRelationship",
        description="Update an existing document relationship.\n\nPermission requirements:\n- User must have UPDATE permission on the document relationship\n- OR UPDATE permission on BOTH source and target documents\n\nUpdatable fields:\n- relationship_type (with validation for annotation_label requirement)\n- annotation_label_id\n- data (JSON payload)\n- corpus_id",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_document_relationship": strawberry.field(
        resolver=m_delete_document_relationship,
        name="deleteDocumentRelationship",
        description="Delete a document relationship.\n\nPermission requirements:\n- User must have DELETE permission on the document relationship\n- OR DELETE permission on BOTH source and target documents",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_document_relationships": strawberry.field(
        resolver=m_delete_document_relationships,
        name="deleteDocumentRelationships",
        description="Delete multiple document relationships at once.\n\nPermission requirements:\n- User must have DELETE permission on each document relationship",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
}
