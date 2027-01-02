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

from typing import Annotated, Any

import strawberry

from config.graphql import enums
from config.graphql._util import strip_unset
from config.graphql.core.auth import require_authenticated
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.core.scalars import GenericScalar
from config.graphql.document_types import INGESTION_SOURCE_GLOBAL_ID_TYPE
from config.graphql.ratelimits import RateLimits, graphql_ratelimit
from opencontractserver.documents.models import IngestionSourceCategory
from opencontractserver.documents.services import IngestionSourceService
from opencontractserver.utils.ids import from_global_id


def ingestion_source_pk(global_id: str) -> str | None:
    """The primary key in the ID of an ingestion source. ``None`` for any other ID."""
    type_name, pk = from_global_id(global_id)
    return pk if type_name == INGESTION_SOURCE_GLOBAL_ID_TYPE else None


def _resolve_source_type(source_type) -> Any:
    """Coerce a graphene Enum to its string value, defaulting to MANUAL."""
    if source_type is None:
        return IngestionSourceCategory.MANUAL
    return source_type.value if hasattr(source_type, "value") else source_type


@strawberry.type(
    name="CreateIngestionSourceMutation",
    description="Create a new ingestion source for document lineage tracking.",
)
class CreateIngestionSourceMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    ingestion_source: None | (
        Annotated[IngestionSourceType, strawberry.lazy("config.graphql.document_types")]
    ) = strawberry.field(name="ingestionSource", default=None)


register_type(
    "CreateIngestionSourceMutation", CreateIngestionSourceMutation, model=None
)


@strawberry.type(
    name="UpdateIngestionSourceMutation",
    description="Update an existing ingestion source.",
)
class UpdateIngestionSourceMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    ingestion_source: None | (
        Annotated[IngestionSourceType, strawberry.lazy("config.graphql.document_types")]
    ) = strawberry.field(name="ingestionSource", default=None)


register_type(
    "UpdateIngestionSourceMutation", UpdateIngestionSourceMutation, model=None
)


@strawberry.type(
    name="DeleteIngestionSourceMutation",
    description="Delete an ingestion source. Existing DocumentPath references become NULL.",
)
class DeleteIngestionSourceMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type(
    "DeleteIngestionSourceMutation", DeleteIngestionSourceMutation, model=None
)


def _mutate_CreateIngestionSourceMutation(
    payload_cls, root, info, name, source_type=None, config=None
):
    """Port of CreateIngestionSourceMutation.mutate"""
    # @login_required — inlined (stub's payload_cls first arg does not match
    # the decorator's (root, info, ...) convention).
    require_authenticated(info)

    @graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)
    def mutate(root, info, name, source_type=None, config=None):
        result = IngestionSourceService.create(
            info.context.user,
            name=name,
            source_type=_resolve_source_type(source_type),
            config=config,
        )
        return payload_cls(
            ok=result.ok,
            message=result.error or "Success",
            ingestion_source=result.value,
        )

    return mutate(root, info, name, source_type=source_type, config=config)


def m_create_ingestion_source(
    info: strawberry.Info,
    config: Annotated[
        GenericScalar | None,
        strawberry.argument(
            name="config", description="Connection details, schedule, etc."
        ),
    ] = strawberry.UNSET,
    name: Annotated[
        str,
        strawberry.argument(
            name="name", description="Human-readable name (e.g. 'alpha_site_crawler')"
        ),
    ] = strawberry.UNSET,
    source_type: Annotated[
        enums.IngestionSourceTypeEnum | None,
        strawberry.argument(
            name="sourceType", description="Category of source (default: MANUAL)"
        ),
    ] = strawberry.UNSET,
) -> CreateIngestionSourceMutation | None:
    kwargs = strip_unset({"config": config, "name": name, "source_type": source_type})
    return _mutate_CreateIngestionSourceMutation(
        CreateIngestionSourceMutation, None, info, **kwargs
    )


def _mutate_UpdateIngestionSourceMutation(payload_cls, root, info, id, **kwargs):
    """Port of UpdateIngestionSourceMutation.mutate"""
    # @login_required — inlined (stub's payload_cls first arg does not match
    # the decorator's (root, info, ...) convention).
    require_authenticated(info)

    @graphql_ratelimit(rate=RateLimits.WRITE_MEDIUM)
    def mutate(root, info, id, **kwargs):
        pk = ingestion_source_pk(id)
        if pk is None:
            return payload_cls(
                ok=False,
                message=IngestionSourceService.NOT_FOUND,
                ingestion_source=None,
            )

        if kwargs.get("source_type") is not None:
            kwargs["source_type"] = _resolve_source_type(kwargs["source_type"])
        result = IngestionSourceService.update(info.context.user, pk, **kwargs)
        return payload_cls(
            ok=result.ok,
            message=result.error or "Success",
            ingestion_source=result.value,
        )

    return mutate(root, info, id, **kwargs)


def m_update_ingestion_source(
    info: strawberry.Info,
    active: Annotated[
        bool | None, strawberry.argument(name="active")
    ] = strawberry.UNSET,
    config: Annotated[
        GenericScalar | None, strawberry.argument(name="config")
    ] = strawberry.UNSET,
    id: Annotated[strawberry.ID, strawberry.argument(name="id")] = strawberry.UNSET,
    name: Annotated[str | None, strawberry.argument(name="name")] = strawberry.UNSET,
    source_type: Annotated[
        enums.IngestionSourceTypeEnum | None, strawberry.argument(name="sourceType")
    ] = strawberry.UNSET,
) -> UpdateIngestionSourceMutation | None:
    kwargs = strip_unset(
        {
            "active": active,
            "config": config,
            "id": id,
            "name": name,
            "source_type": source_type,
        }
    )
    return _mutate_UpdateIngestionSourceMutation(
        UpdateIngestionSourceMutation, None, info, **kwargs
    )


def _mutate_DeleteIngestionSourceMutation(payload_cls, root, info, id):
    """Port of DeleteIngestionSourceMutation.mutate"""
    # @login_required — inlined (stub's payload_cls first arg does not match
    # the decorator's (root, info, ...) convention).
    require_authenticated(info)

    @graphql_ratelimit(rate=RateLimits.WRITE_LIGHT)
    def mutate(root, info, id):
        pk = ingestion_source_pk(id)
        if pk is None:
            return payload_cls(ok=False, message=IngestionSourceService.NOT_FOUND)
        result = IngestionSourceService.delete(info.context.user, pk)
        return payload_cls(ok=result.ok, message=result.error or "Success")

    return mutate(root, info, id)


def m_delete_ingestion_source(
    info: strawberry.Info,
    id: Annotated[strawberry.ID, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteIngestionSourceMutation | None:
    kwargs = strip_unset({"id": id})
    return _mutate_DeleteIngestionSourceMutation(
        DeleteIngestionSourceMutation, None, info, **kwargs
    )


MUTATION_FIELDS = {
    "create_ingestion_source": strawberry.field(
        resolver=m_create_ingestion_source,
        name="createIngestionSource",
        description="Create a new ingestion source for document lineage tracking.",
    ),
    "update_ingestion_source": strawberry.field(
        resolver=m_update_ingestion_source,
        name="updateIngestionSource",
        description="Update an existing ingestion source.",
    ),
    "delete_ingestion_source": strawberry.field(
        resolver=m_delete_ingestion_source,
        name="deleteIngestionSource",
        description="Delete an ingestion source. Existing DocumentPath references become NULL.",
    ),
}
