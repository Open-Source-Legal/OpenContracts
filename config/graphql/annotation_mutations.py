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
from typing import Annotated, Literal

import strawberry
from django.core.exceptions import ValidationError

from config.graphql import enums
from config.graphql._util import strip_unset
from config.graphql.core.auth import require_authenticated
from config.graphql.core.mutations import drf_deletion, drf_mutation
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.core.scalars import GenericScalar
from config.graphql.ratelimits import (
    RateLimited,
    get_user_tier_rate,
    graphql_ratelimit_dynamic,
)
from config.graphql.serializers import AnnotationSerializer
from opencontractserver.annotations.models import (
    Annotation,
    Note,
    validate_link_url,
)
from opencontractserver.annotations.services import (
    AnnotationService,
    GeographicAnnotationService,
    NoteService,
    RelationshipEdit,
    RelationshipService,
)
from opencontractserver.types.enums import LabelType
from opencontractserver.utils.ids import from_global_id

logger = logging.getLogger(__name__)


@graphql_ratelimit_dynamic(get_rate=get_user_tier_rate("WRITE_LIGHT"), group="mutate")
def _write_light_rate_gate(root, info, **kwargs):
    """Rate-limit gate with the ``(root, info)`` shape core decorators expect.

    graphene applied ``@graphql_ratelimit_dynamic`` directly to each
    ``mutate(root, info, ...)`` classmethod; the strawberry mutate stubs take
    ``payload_cls`` as their first positional argument, which does not match
    that calling convention, so the decorator is hoisted onto this no-op and
    invoked at the top of each rate-limited stub. ``group="mutate"`` preserves
    the shared graphene bucket (every graphene mutation's func was literally
    named ``mutate``, so they all shared one rate group).
    """
    return None


def _format_link_url_error(exc: ValidationError) -> str:
    """Surface a stable, human-readable link_url validation error.

    ``str(ValidationError({"link_url": "..."}))`` returns a Python
    ``[" {'link_url': ['...']} "]`` string that leaks internal structure.
    Pull the first message off the dict so the user sees a clean sentence.
    """
    detail = getattr(exc, "message_dict", None)
    if detail:
        messages = detail.get("link_url", []) or []
        if messages:
            return str(messages[0])
    return "link_url failed validation."


def _create_geographic_annotation(
    payload_cls,
    info,
    geocode_label_type: Literal["country", "state", "city"],
    *,
    corpus_id,
    document_id,
    annotation_type,
    raw_text,
    **fields,
):
    """Shared body of the country, state and city mutations.

    The answer says whether the place is on the map now, or what could help.
    """
    annotation, error = GeographicAnnotationService.create(
        info.context.user,
        geocode_label_type,
        corpus_pk=from_global_id(corpus_id)[1],
        document_pk=from_global_id(document_id)[1],
        # Re-wrap the raw enum value; see _mutate_AddAnnotation.
        annotation_type=LabelType(annotation_type).value,
        raw_text=raw_text,
        **fields,
    )
    if error:
        return payload_cls(ok=False, message=error, annotation=None, geocoded=False)
    if annotation.data["geocoded"]:
        message = f"Resolved '{raw_text}' to '{annotation.data['canonical_name']}'"
    else:
        message = (
            f"Annotation created but '{raw_text}' did not resolve to a "
            f"known {geocode_label_type}; pin omitted from map "
            "aggregation. Pass country_hint / state_hint to disambiguate."
        )
    return payload_cls(
        ok=True,
        message=message,
        annotation=annotation,
        geocoded=annotation.data["geocoded"],
    )


@strawberry.type(name="AddAnnotation")
class AddAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    annotation: None | (
        Annotated[AnnotationType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="annotation", default=None)


register_type("AddAnnotation", AddAnnotation, model=None)


@strawberry.type(
    name="AddUrlAnnotation",
    description="Create an annotation labelled ``OC_URL`` with a click-through URL.\n\nConvenience wrapper over ``AddAnnotation``: ensures the corpus has an\n``OC_URL`` label (creating it if absent) and stamps ``link_url`` on the\nresulting annotation so the frontend renders the highlighted text as a\nclickable hyperlink.",
)
class AddUrlAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    annotation: None | (
        Annotated[AnnotationType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="annotation", default=None)


register_type("AddUrlAnnotation", AddUrlAnnotation, model=None)


@strawberry.type(
    name="AddCountryAnnotation",
    description="Create an annotation labelled ``OC_COUNTRY`` with offline-geocoded data.\n\nMirrors :class:`AddUrlAnnotation` but routes through the bundled\ngeocoding service (see :mod:`opencontractserver.utils.geocoding`).\n``country_hint`` is intentionally absent — the country lookup is\nself-disambiguating.",
)
class AddCountryAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    annotation: None | (
        Annotated[AnnotationType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="annotation", default=None)
    geocoded: bool | None = strawberry.field(
        name="geocoded",
        description="True if the offline geocoder resolved the span; False when the annotation was created but no map pin was generated.",
        default=None,
    )


register_type("AddCountryAnnotation", AddCountryAnnotation, model=None)


@strawberry.type(
    name="AddStateAnnotation",
    description="Create an annotation labelled ``OC_STATE`` with offline-geocoded data.\n\n``country_hint`` narrows the candidate pool to a single country; today\nthe bundled state dataset is US-only, so the hint mostly exists as a\nforward-compatibility hook for when non-US first-level admin\ndivisions are added.",
)
class AddStateAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    annotation: None | (
        Annotated[AnnotationType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="annotation", default=None)
    geocoded: bool | None = strawberry.field(
        name="geocoded",
        description="True if the offline geocoder resolved the span; False when the annotation was created but no map pin was generated.",
        default=None,
    )


register_type("AddStateAnnotation", AddStateAnnotation, model=None)


@strawberry.type(
    name="AddCityAnnotation",
    description='Create an annotation labelled ``OC_CITY`` with offline-geocoded data.\n\n``country_hint`` / ``state_hint`` resolve via the same indexes the\nmain lookup uses, so any recognised form ("France" / "FR" / "Texas"\n/ "TX") works. Hints narrow the candidate pool BEFORE the\nexact / alias / fuzzy chain runs, so a hinted ambiguous string\n(e.g. "Paris" + state_hint="TX") prefers the right row even when\nmultiple rows are exact name matches.',
)
class AddCityAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    annotation: None | (
        Annotated[AnnotationType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="annotation", default=None)
    geocoded: bool | None = strawberry.field(
        name="geocoded",
        description="True if the offline geocoder resolved the span; False when the annotation was created but no map pin was generated.",
        default=None,
    )


register_type("AddCityAnnotation", AddCityAnnotation, model=None)


@strawberry.type(name="RemoveAnnotation")
class RemoveAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("RemoveAnnotation", RemoveAnnotation, model=None)


@strawberry.type(name="UpdateAnnotation")
class UpdateAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj_id: strawberry.ID | None = strawberry.field(name="objId", default=None)


register_type("UpdateAnnotation", UpdateAnnotation, model=None)


@strawberry.type(name="AddDocTypeAnnotation")
class AddDocTypeAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    annotation: None | (
        Annotated[AnnotationType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="annotation", default=None)


register_type("AddDocTypeAnnotation", AddDocTypeAnnotation, model=None)


@strawberry.type(name="ApproveAnnotation")
class ApproveAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    user_feedback: None | (
        Annotated[UserFeedbackType, strawberry.lazy("config.graphql.user_types")]
    ) = strawberry.field(name="userFeedback", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("ApproveAnnotation", ApproveAnnotation, model=None)


@strawberry.type(name="RejectAnnotation")
class RejectAnnotation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    user_feedback: None | (
        Annotated[UserFeedbackType, strawberry.lazy("config.graphql.user_types")]
    ) = strawberry.field(name="userFeedback", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("RejectAnnotation", RejectAnnotation, model=None)


@strawberry.type(name="AddRelationship")
class AddRelationship:
    ok: bool | None = strawberry.field(name="ok", default=None)
    relationship: None | (
        Annotated[RelationshipType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="relationship", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("AddRelationship", AddRelationship, model=None)


@strawberry.type(name="RemoveRelationship")
class RemoveRelationship:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("RemoveRelationship", RemoveRelationship, model=None)


@strawberry.type(name="RemoveRelationships")
class RemoveRelationships:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("RemoveRelationships", RemoveRelationships, model=None)


@strawberry.type(
    name="UpdateRelationship",
    description="Update an existing relationship by adding or removing annotations\nfrom source or target sets.",
)
class UpdateRelationship:
    ok: bool | None = strawberry.field(name="ok", default=None)
    relationship: None | (
        Annotated[RelationshipType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="relationship", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("UpdateRelationship", UpdateRelationship, model=None)


@strawberry.type(name="UpdateRelations")
class UpdateRelations:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("UpdateRelations", UpdateRelations, model=None)


@strawberry.type(
    name="UpdateNote",
    description="Mutation to update a note's content, creating a new version in the process.\nOnly the note creator can update their notes.",
)
class UpdateNote:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[NoteType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="obj", default=None)
    version: int | None = strawberry.field(
        name="version", description="The new version number after update", default=None
    )


register_type("UpdateNote", UpdateNote, model=None)


@strawberry.type(
    name="DeleteNote",
    description="Mutation to delete a note. Only the creator can delete their notes.",
)
class DeleteNote:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteNote", DeleteNote, model=None)


@strawberry.type(
    name="CreateNote", description="Mutation to create a new note for a document."
)
class CreateNote:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[NoteType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateNote", CreateNote, model=None)


def _mutate_AddAnnotation(
    payload_cls,
    root,
    info,
    json,
    page,
    raw_text,
    corpus_id,
    document_id,
    annotation_label_id,
    annotation_type,
    long_description=None,
    link_url=None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:259

    Port of AddAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined because mutate stubs take
    # ``payload_cls`` as their first positional argument, which does not
    # match core.auth's ``(root, info, ...)`` calling convention.
    require_authenticated(info)
    # @graphql_ratelimit_dynamic(get_rate=get_user_tier_rate("WRITE_LIGHT")) —
    # inlined for the same reason; raises RateLimitExceeded when over.
    _write_light_rate_gate(root, info)
    # graphene passed the LabelType enum member; the strawberry wrapper
    # unwraps it to its raw string value — re-wrap so the verbatim body's
    # ``annotation_type.value`` keeps working.
    annotation_type = LabelType(annotation_type)

    if link_url:
        try:
            validate_link_url(link_url)
        except ValidationError as exc:
            return payload_cls(
                ok=False, annotation=None, message=_format_link_url_error(exc)
            )

    annotation, error = AnnotationService.create(
        info.context.user,
        corpus_pk=from_global_id(corpus_id)[1],
        document_pk=from_global_id(document_id)[1],
        label_pk=from_global_id(annotation_label_id)[1],
        page=page,
        raw_text=raw_text,
        long_description=long_description,
        json=json,
        annotation_type=annotation_type.value,
        # Normalise empty string to None so the column ends up NULL
        # (the ``if link_url:`` guard above only protects the validator
        # call, not the persisted value).
        link_url=link_url or None,
    )
    return payload_cls(
        ok=not error, message=error or "Annotation created", annotation=annotation
    )


def m_add_annotation(
    info: strawberry.Info,
    annotation_label_id: Annotated[
        str,
        strawberry.argument(
            name="annotationLabelId",
            description="Id of the label that is applied via this annotation.",
        ),
    ] = strawberry.UNSET,
    annotation_type: Annotated[
        enums.LabelType, strawberry.argument(name="annotationType")
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of the corpus this annotation is for."
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str,
        strawberry.argument(
            name="documentId", description="Id of the document this annotation is on."
        ),
    ] = strawberry.UNSET,
    json: Annotated[
        GenericScalar,
        strawberry.argument(
            name="json", description="New-style JSON for multipage annotations"
        ),
    ] = strawberry.UNSET,
    link_url: Annotated[
        str | None,
        strawberry.argument(
            name="linkUrl",
            description="Optional URL opened on click. Restricted to http(s):// or site-relative paths; intended for OC_URL annotations.",
        ),
    ] = strawberry.UNSET,
    long_description: Annotated[
        str | None,
        strawberry.argument(
            name="longDescription",
            description="Optional markdown description for this annotation.",
        ),
    ] = strawberry.UNSET,
    page: Annotated[
        int,
        strawberry.argument(
            name="page", description="What page is this annotation on (0-indexed)"
        ),
    ] = strawberry.UNSET,
    raw_text: Annotated[
        str,
        strawberry.argument(
            name="rawText", description="What is the raw text of the annotation?"
        ),
    ] = strawberry.UNSET,
) -> AddAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_label_id": annotation_label_id,
            "annotation_type": annotation_type,
            "corpus_id": corpus_id,
            "document_id": document_id,
            "json": json,
            "link_url": link_url,
            "long_description": long_description,
            "page": page,
            "raw_text": raw_text,
        }
    )
    return _mutate_AddAnnotation(AddAnnotation, None, info, **kwargs)


def _mutate_AddUrlAnnotation(
    payload_cls,
    root,
    info,
    json,
    page,
    raw_text,
    corpus_id,
    document_id,
    annotation_type,
    link_url,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:367

    Port of AddUrlAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)
    # @graphql_ratelimit_dynamic (WRITE_LIGHT) — inlined; see _mutate_AddAnnotation.
    _write_light_rate_gate(root, info)
    # Re-wrap the raw enum value; see _mutate_AddAnnotation.
    annotation_type = LabelType(annotation_type)

    try:
        validate_link_url(link_url)
    except ValidationError as exc:
        return payload_cls(
            ok=False, annotation=None, message=_format_link_url_error(exc)
        )

    annotation, error = AnnotationService.create_link(
        info.context.user,
        corpus_pk=from_global_id(corpus_id)[1],
        document_pk=from_global_id(document_id)[1],
        annotation_type=annotation_type.value,
        link_url=link_url,
        page=page,
        raw_text=raw_text,
        json=json,
    )
    return payload_cls(
        ok=not error, message=error or "URL annotation created", annotation=annotation
    )


def m_add_url_annotation(
    info: strawberry.Info,
    annotation_type: Annotated[
        enums.LabelType,
        strawberry.argument(
            name="annotationType",
            description="Annotation type: TOKEN_LABEL for PDFs, SPAN_LABEL for text.",
        ),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of the corpus this annotation is for."
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str,
        strawberry.argument(
            name="documentId", description="ID of the document this annotation is on."
        ),
    ] = strawberry.UNSET,
    json: Annotated[
        GenericScalar,
        strawberry.argument(
            name="json", description="New-style JSON for multipage annotations."
        ),
    ] = strawberry.UNSET,
    link_url: Annotated[
        str,
        strawberry.argument(
            name="linkUrl", description="The target URL to open on click."
        ),
    ] = strawberry.UNSET,
    page: Annotated[
        int,
        strawberry.argument(
            name="page", description="What page is this annotation on (0-indexed)."
        ),
    ] = strawberry.UNSET,
    raw_text: Annotated[
        str,
        strawberry.argument(name="rawText", description="The raw text being linked."),
    ] = strawberry.UNSET,
) -> AddUrlAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_type": annotation_type,
            "corpus_id": corpus_id,
            "document_id": document_id,
            "json": json,
            "link_url": link_url,
            "page": page,
            "raw_text": raw_text,
        }
    )
    return _mutate_AddUrlAnnotation(AddUrlAnnotation, None, info, **kwargs)


def _mutate_AddCountryAnnotation(
    payload_cls,
    root,
    info,
    json,
    page,
    raw_text,
    corpus_id,
    document_id,
    annotation_type,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:634

    Port of AddCountryAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)
    # @graphql_ratelimit_dynamic (WRITE_LIGHT) — inlined; see _mutate_AddAnnotation.
    _write_light_rate_gate(root, info)
    return _create_geographic_annotation(
        payload_cls,
        info,
        "country",
        corpus_id=corpus_id,
        document_id=document_id,
        annotation_type=annotation_type,
        page=page,
        raw_text=raw_text,
        json=json,
    )


def m_add_country_annotation(
    info: strawberry.Info,
    annotation_type: Annotated[
        enums.LabelType,
        strawberry.argument(
            name="annotationType",
            description="Annotation type: TOKEN_LABEL for PDFs, SPAN_LABEL for text.",
        ),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of the corpus this annotation is for."
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str,
        strawberry.argument(
            name="documentId", description="ID of the document this annotation is on."
        ),
    ] = strawberry.UNSET,
    json: Annotated[
        GenericScalar,
        strawberry.argument(
            name="json", description="New-style JSON for multipage annotations."
        ),
    ] = strawberry.UNSET,
    page: Annotated[
        int,
        strawberry.argument(
            name="page", description="What page is this annotation on (0-indexed)."
        ),
    ] = strawberry.UNSET,
    raw_text: Annotated[
        str,
        strawberry.argument(
            name="rawText",
            description="The raw text identifying the country (e.g. 'France', 'FR').",
        ),
    ] = strawberry.UNSET,
) -> AddCountryAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_type": annotation_type,
            "corpus_id": corpus_id,
            "document_id": document_id,
            "json": json,
            "page": page,
            "raw_text": raw_text,
        }
    )
    return _mutate_AddCountryAnnotation(AddCountryAnnotation, None, info, **kwargs)


def _mutate_AddStateAnnotation(
    payload_cls,
    root,
    info,
    json,
    page,
    raw_text,
    corpus_id,
    document_id,
    annotation_type,
    country_hint=None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:712

    Port of AddStateAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)
    # @graphql_ratelimit_dynamic (WRITE_LIGHT) — inlined; see _mutate_AddAnnotation.
    _write_light_rate_gate(root, info)
    return _create_geographic_annotation(
        payload_cls,
        info,
        "state",
        corpus_id=corpus_id,
        document_id=document_id,
        annotation_type=annotation_type,
        page=page,
        raw_text=raw_text,
        json=json,
        country_hint=country_hint,
    )


def m_add_state_annotation(
    info: strawberry.Info,
    annotation_type: Annotated[
        enums.LabelType, strawberry.argument(name="annotationType")
    ] = strawberry.UNSET,
    corpus_id: Annotated[str, strawberry.argument(name="corpusId")] = strawberry.UNSET,
    country_hint: Annotated[
        str | None,
        strawberry.argument(
            name="countryHint",
            description="Optional country to disambiguate the state (default: United States, the only first-level admin set bundled today).",
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str, strawberry.argument(name="documentId")
    ] = strawberry.UNSET,
    json: Annotated[GenericScalar, strawberry.argument(name="json")] = strawberry.UNSET,
    page: Annotated[int, strawberry.argument(name="page")] = strawberry.UNSET,
    raw_text: Annotated[
        str,
        strawberry.argument(
            name="rawText",
            description="The raw text identifying the state (e.g. 'Texas', 'TX').",
        ),
    ] = strawberry.UNSET,
) -> AddStateAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_type": annotation_type,
            "corpus_id": corpus_id,
            "country_hint": country_hint,
            "document_id": document_id,
            "json": json,
            "page": page,
            "raw_text": raw_text,
        }
    )
    return _mutate_AddStateAnnotation(AddStateAnnotation, None, info, **kwargs)


def _mutate_AddCityAnnotation(
    payload_cls,
    root,
    info,
    json,
    page,
    raw_text,
    corpus_id,
    document_id,
    annotation_type,
    country_hint=None,
    state_hint=None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:800

    Port of AddCityAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)
    # @graphql_ratelimit_dynamic (WRITE_LIGHT) — inlined; see _mutate_AddAnnotation.
    _write_light_rate_gate(root, info)
    return _create_geographic_annotation(
        payload_cls,
        info,
        "city",
        corpus_id=corpus_id,
        document_id=document_id,
        annotation_type=annotation_type,
        page=page,
        raw_text=raw_text,
        json=json,
        country_hint=country_hint,
        state_hint=state_hint,
    )


def m_add_city_annotation(
    info: strawberry.Info,
    annotation_type: Annotated[
        enums.LabelType, strawberry.argument(name="annotationType")
    ] = strawberry.UNSET,
    corpus_id: Annotated[str, strawberry.argument(name="corpusId")] = strawberry.UNSET,
    country_hint: Annotated[
        str | None,
        strawberry.argument(
            name="countryHint",
            description="Optional country to narrow candidate cities.",
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str, strawberry.argument(name="documentId")
    ] = strawberry.UNSET,
    json: Annotated[GenericScalar, strawberry.argument(name="json")] = strawberry.UNSET,
    page: Annotated[int, strawberry.argument(name="page")] = strawberry.UNSET,
    raw_text: Annotated[
        str,
        strawberry.argument(
            name="rawText",
            description="The raw text identifying the city. Disambiguation hints are recommended for ambiguous names (e.g. 'Paris', 'Springfield').",
        ),
    ] = strawberry.UNSET,
    state_hint: Annotated[
        str | None,
        strawberry.argument(
            name="stateHint",
            description="Optional state / first-level admin division (only applied when the country is the US in the bundled dataset).",
        ),
    ] = strawberry.UNSET,
) -> AddCityAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_type": annotation_type,
            "corpus_id": corpus_id,
            "country_hint": country_hint,
            "document_id": document_id,
            "json": json,
            "page": page,
            "raw_text": raw_text,
            "state_hint": state_hint,
        }
    )
    return _mutate_AddCityAnnotation(AddCityAnnotation, None, info, **kwargs)


def _mutate_RemoveAnnotation(payload_cls, root, info, annotation_id):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:66

    Port of RemoveAnnotation.mutate

    Serves both ``removeAnnotation`` and ``removeDocTypeAnnotation`` (the
    graphene schema mounted the same ``RemoveAnnotation`` mutation class on
    both fields).
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    try:
        result = AnnotationService.delete(
            info.context.user, from_global_id(annotation_id)[1]
        )
        return payload_cls(
            ok=result.ok, message=result.error or "Annotation deleted successfully"
        )
    except Exception as e:
        logger.error(f"Error deleting annotation {annotation_id}: {e}")
        return payload_cls(ok=False, message="An unexpected error occurred")


def m_remove_annotation(
    info: strawberry.Info,
    annotation_id: Annotated[
        str,
        strawberry.argument(
            name="annotationId",
            description="Id of the annotation that is to be deleted.",
        ),
    ] = strawberry.UNSET,
) -> RemoveAnnotation | None:
    kwargs = strip_unset({"annotation_id": annotation_id})
    return _mutate_RemoveAnnotation(RemoveAnnotation, None, info, **kwargs)


def m_update_annotation(
    info: strawberry.Info,
    annotation_label: Annotated[
        str | None, strawberry.argument(name="annotationLabel")
    ] = strawberry.UNSET,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
    json: Annotated[
        GenericScalar | None, strawberry.argument(name="json")
    ] = strawberry.UNSET,
    link_url: Annotated[
        str | None,
        strawberry.argument(
            name="linkUrl",
            description="Optional click-through URL for OC_URL annotations. Pass an empty string to clear an existing URL. Restricted to http(s):// or site-relative paths.",
        ),
    ] = strawberry.UNSET,
    long_description: Annotated[
        str | None, strawberry.argument(name="longDescription")
    ] = strawberry.UNSET,
    page: Annotated[int | None, strawberry.argument(name="page")] = strawberry.UNSET,
    raw_text: Annotated[
        str | None, strawberry.argument(name="rawText")
    ] = strawberry.UNSET,
) -> UpdateAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_label": annotation_label,
            "id": id,
            "json": json,
            "link_url": link_url,
            "long_description": long_description,
            "page": page,
            "raw_text": raw_text,
        }
    )
    return drf_mutation(
        payload_cls=UpdateAnnotation,
        model=Annotation,
        serializer=AnnotationSerializer,
        type_name="AnnotationType",
        pk_fields=("annotation_label",),
        lookup_field="id",
        root=None,
        info=info,
        kwargs=kwargs,
    )


def _mutate_AddDocTypeAnnotation(
    payload_cls, root, info, corpus_id, document_id, annotation_label_id
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:857

    Port of AddDocTypeAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    annotation, error = AnnotationService.create(
        info.context.user,
        corpus_pk=from_global_id(corpus_id)[1],
        document_pk=from_global_id(document_id)[1],
        label_pk=from_global_id(annotation_label_id)[1],
    )
    return payload_cls(
        ok=not error, message=error or "Annotation created", annotation=annotation
    )


def m_add_doc_type_annotation(
    info: strawberry.Info,
    annotation_label_id: Annotated[
        str,
        strawberry.argument(
            name="annotationLabelId",
            description="Id of the label that is applied via this annotation.",
        ),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of the corpus this annotation is for."
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str,
        strawberry.argument(
            name="documentId", description="Id of the document this annotation is on."
        ),
    ] = strawberry.UNSET,
) -> AddDocTypeAnnotation | None:
    kwargs = strip_unset(
        {
            "annotation_label_id": annotation_label_id,
            "corpus_id": corpus_id,
            "document_id": document_id,
        }
    )
    return _mutate_AddDocTypeAnnotation(AddDocTypeAnnotation, None, info, **kwargs)


def m_remove_doc_type_annotation(
    info: strawberry.Info,
    annotation_id: Annotated[
        str,
        strawberry.argument(
            name="annotationId",
            description="Id of the annotation that is to be deleted.",
        ),
    ] = strawberry.UNSET,
) -> RemoveAnnotation | None:
    kwargs = strip_unset({"annotation_id": annotation_id})
    return _mutate_RemoveAnnotation(RemoveAnnotation, None, info, **kwargs)


def _mutate_ApproveAnnotation(payload_cls, root, info, annotation_id, comment=None):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:142

    Port of ApproveAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    from opencontractserver.feedback.services import UserFeedbackService

    annotation_pk = from_global_id(annotation_id)[1]
    result = UserFeedbackService.approve_annotation(
        info.context.user,
        annotation_pk,
        comment=comment,
    )
    if not result.ok:
        return payload_cls(ok=False, user_feedback=None, message=result.error)
    return payload_cls(
        ok=True, user_feedback=result.value, message="Annotation approved"
    )


def m_approve_annotation(
    info: strawberry.Info,
    annotation_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="annotationId", description="ID of the annotation to approve"
        ),
    ] = strawberry.UNSET,
    comment: Annotated[
        str | None,
        strawberry.argument(
            name="comment", description="Optional comment for the approval"
        ),
    ] = strawberry.UNSET,
) -> ApproveAnnotation | None:
    kwargs = strip_unset({"annotation_id": annotation_id, "comment": comment})
    return _mutate_ApproveAnnotation(ApproveAnnotation, None, info, **kwargs)


def _mutate_RejectAnnotation(payload_cls, root, info, annotation_id, comment=None):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:113

    Port of RejectAnnotation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    from opencontractserver.feedback.services import UserFeedbackService

    annotation_pk = from_global_id(annotation_id)[1]
    result = UserFeedbackService.reject_annotation(
        info.context.user,
        annotation_pk,
        comment=comment,
    )
    if not result.ok:
        return payload_cls(ok=False, user_feedback=None, message=result.error)
    return payload_cls(
        ok=True, user_feedback=result.value, message="Annotation rejected"
    )


def m_reject_annotation(
    info: strawberry.Info,
    annotation_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="annotationId", description="ID of the annotation to reject"
        ),
    ] = strawberry.UNSET,
    comment: Annotated[
        str | None,
        strawberry.argument(
            name="comment", description="Optional comment for the rejection"
        ),
    ] = strawberry.UNSET,
) -> RejectAnnotation | None:
    kwargs = strip_unset({"annotation_id": annotation_id, "comment": comment})
    return _mutate_RejectAnnotation(RejectAnnotation, None, info, **kwargs)


def _mutate_AddRelationship(
    payload_cls,
    root,
    info,
    source_ids,
    target_ids,
    relationship_label_id,
    corpus_id,
    document_id,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:969

    Port of AddRelationship.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    try:
        # Something that is no number gets the answer for a missing row.
        source_pks = [int(from_global_id(each)[1]) for each in source_ids]
        target_pks = [int(from_global_id(each)[1]) for each in target_ids]
        label_pk = int(from_global_id(relationship_label_id)[1])
        corpus_pk = int(from_global_id(corpus_id)[1])
        document_pk = int(from_global_id(document_id)[1])
    except Exception:
        return payload_cls(
            ok=False, relationship=None, message=RelationshipService.PLACE_NOT_FOUND
        )

    relationship, error = RelationshipService.create(
        info.context.user,
        corpus_pk=corpus_pk,
        document_pk=document_pk,
        label_pk=label_pk,
        source_pks=source_pks,
        target_pks=target_pks,
    )
    return payload_cls(
        ok=not error,
        relationship=relationship,
        message=error or "Relationship created successfully",
    )


def m_add_relationship(
    info: strawberry.Info,
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of the corpus for this relationship."
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str,
        strawberry.argument(
            name="documentId", description="ID of the document for this relationship."
        ),
    ] = strawberry.UNSET,
    relationship_label_id: Annotated[
        str,
        strawberry.argument(
            name="relationshipLabelId",
            description="ID of the label for this relationship.",
        ),
    ] = strawberry.UNSET,
    source_ids: Annotated[
        list[str | None],
        strawberry.argument(
            name="sourceIds",
            description="List of ids of the tokens in the source annotation",
        ),
    ] = strawberry.UNSET,
    target_ids: Annotated[
        list[str | None],
        strawberry.argument(
            name="targetIds",
            description="List of ids of the target tokens in the label",
        ),
    ] = strawberry.UNSET,
) -> AddRelationship | None:
    kwargs = strip_unset(
        {
            "corpus_id": corpus_id,
            "document_id": document_id,
            "relationship_label_id": relationship_label_id,
            "source_ids": source_ids,
            "target_ids": target_ids,
        }
    )
    return _mutate_AddRelationship(AddRelationship, None, info, **kwargs)


def _mutate_RemoveRelationship(payload_cls, root, info, relationship_id):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:906

    Port of RemoveRelationship.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    try:
        result = RelationshipService.delete(
            info.context.user, from_global_id(relationship_id)[1]
        )
        return payload_cls(
            ok=result.ok, message=result.error or "Relationship deleted successfully"
        )
    except Exception as e:
        logger.error(f"Error deleting relationship {relationship_id}: {e}")
        return payload_cls(ok=False, message="An unexpected error occurred")


def m_remove_relationship(
    info: strawberry.Info,
    relationship_id: Annotated[
        str,
        strawberry.argument(
            name="relationshipId",
            description="Id of the relationship that is to be deleted.",
        ),
    ] = strawberry.UNSET,
) -> RemoveRelationship | None:
    kwargs = strip_unset({"relationship_id": relationship_id})
    return _mutate_RemoveRelationship(RemoveRelationship, None, info, **kwargs)


def _mutate_RemoveRelationships(payload_cls, root, info, relationship_ids):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:1097

    Port of RemoveRelationships.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    result = RelationshipService.delete_all(
        info.context.user, [from_global_id(each)[1] for each in relationship_ids]
    )
    return payload_cls(ok=result.ok, message=result.error or "Success")


def m_remove_relationships(
    info: strawberry.Info,
    relationship_ids: Annotated[
        list[str | None] | None, strawberry.argument(name="relationshipIds")
    ] = strawberry.UNSET,
) -> RemoveRelationships | None:
    kwargs = strip_unset({"relationship_ids": relationship_ids})
    return _mutate_RemoveRelationships(RemoveRelationships, None, info, **kwargs)


def _mutate_UpdateRelationship(
    payload_cls,
    root,
    info,
    relationship_id,
    add_source_ids=None,
    add_target_ids=None,
    remove_source_ids=None,
    remove_target_ids=None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:1152

    Port of UpdateRelationship.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    def pks(global_ids):
        return [from_global_id(each or "")[1] for each in global_ids or []]

    try:
        relationship, error = RelationshipService.change_ends(
            info.context.user,
            from_global_id(relationship_id)[1],
            add_sources=pks(add_source_ids),
            add_targets=pks(add_target_ids),
            remove_sources=pks(remove_source_ids),
            remove_targets=pks(remove_target_ids),
        )
        return payload_cls(
            ok=not error,
            relationship=relationship,
            message=error or "Relationship updated successfully",
        )
    except (TypeError, ValueError, OverflowError):
        return payload_cls(
            ok=False, relationship=None, message=RelationshipService.NOT_FOUND
        )
    except Exception:
        logger.exception("Error updating relationship")
        return payload_cls(
            ok=False, relationship=None, message="Error updating relationship."
        )


def m_update_relationship(
    info: strawberry.Info,
    add_source_ids: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="addSourceIds", description="List of annotation IDs to add as sources"
        ),
    ] = strawberry.UNSET,
    add_target_ids: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="addTargetIds", description="List of annotation IDs to add as targets"
        ),
    ] = strawberry.UNSET,
    relationship_id: Annotated[
        str,
        strawberry.argument(
            name="relationshipId", description="ID of the relationship to update"
        ),
    ] = strawberry.UNSET,
    remove_source_ids: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="removeSourceIds",
            description="List of annotation IDs to remove from sources",
        ),
    ] = strawberry.UNSET,
    remove_target_ids: Annotated[
        list[str | None] | None,
        strawberry.argument(
            name="removeTargetIds",
            description="List of annotation IDs to remove from targets",
        ),
    ] = strawberry.UNSET,
) -> UpdateRelationship | None:
    kwargs = strip_unset(
        {
            "add_source_ids": add_source_ids,
            "add_target_ids": add_target_ids,
            "relationship_id": relationship_id,
            "remove_source_ids": remove_source_ids,
            "remove_target_ids": remove_target_ids,
        }
    )
    return _mutate_UpdateRelationship(UpdateRelationship, None, info, **kwargs)


def _relationship_edit(item) -> RelationshipEdit | None:
    """``None`` for an item that leaves something out or has an ID that is no number.

    graphene passed ``RelationInputType`` items as dict-like objects
    (``relationship["id"]``); strawberry passes dataclass instances, so
    the fields are read via attribute access.
    """
    try:
        return RelationshipEdit(
            pk=int(from_global_id(item.id)[1]),
            label_pk=int(from_global_id(item.relationship_label_id)[1]),
            corpus_pk=int(from_global_id(item.corpus_id)[1]),
            document_pk=int(from_global_id(item.document_id)[1]),
            source_pks=[int(from_global_id(each)[1]) for each in item.source_ids],
            target_pks=[int(from_global_id(each)[1]) for each in item.target_ids],
        )
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _mutate_UpdateRelations(payload_cls, root, info, relationships):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:1290

    Port of UpdateRelations.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    result = RelationshipService.edit_all(
        info.context.user, [_relationship_edit(item) for item in relationships or []]
    )
    return payload_cls(ok=result.ok, message=result.error or "Success")


def m_update_relationships(
    info: strawberry.Info,
    relationships: Annotated[
        None
        | (
            list[
                None
                | (
                    Annotated[
                        RelationInputType,
                        strawberry.lazy("config.graphql.annotation_types"),
                    ]
                )
            ]
        ),
        strawberry.argument(name="relationships"),
    ] = strawberry.UNSET,
) -> UpdateRelations | None:
    kwargs = strip_unset({"relationships": relationships})
    return _mutate_UpdateRelations(UpdateRelations, None, info, **kwargs)


def _mutate_UpdateNote(payload_cls, root, info, note_id, new_content, title=None):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:1356

    Port of UpdateNote.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    try:
        edit, error = NoteService.update_note(
            info.context.user,
            from_global_id(note_id)[1],
            content=new_content,
            title=title,
        )
        if error:
            return payload_cls(ok=False, message=error, obj=None, version=None)
        if edit.is_new:
            message = f"Note updated successfully. Now at version {edit.version}."
        else:
            message = "No changes detected. Note remains at current version."
        return payload_cls(
            ok=True, message=message, obj=edit.note, version=edit.version
        )

    except Exception as e:
        logger.error(f"Error updating note: {e}")
        return payload_cls(
            ok=False,
            message=f"Failed to update note: {str(e)}",
            obj=None,
            version=None,
        )


def m_update_note(
    info: strawberry.Info,
    new_content: Annotated[
        str,
        strawberry.argument(
            name="newContent", description="New markdown content for the note"
        ),
    ] = strawberry.UNSET,
    note_id: Annotated[
        strawberry.ID,
        strawberry.argument(name="noteId", description="ID of the note to update"),
    ] = strawberry.UNSET,
    title: Annotated[
        str | None,
        strawberry.argument(
            name="title", description="Optional new title for the note"
        ),
    ] = strawberry.UNSET,
) -> UpdateNote | None:
    kwargs = strip_unset(
        {"new_content": new_content, "note_id": note_id, "title": title}
    )
    return _mutate_UpdateNote(UpdateNote, None, info, **kwargs)


def m_delete_note(
    info: strawberry.Info,
    id: Annotated[str, strawberry.argument(name="id")] = strawberry.UNSET,
) -> DeleteNote | None:
    kwargs = strip_unset({"id": id})
    return drf_deletion(
        payload_cls=DeleteNote,
        model=Note,
        lookup_field="id",
        root=None,
        info=info,
        kwargs=kwargs,
    )


def _mutate_CreateNote(
    payload_cls, root, info, document_id, title, content, corpus_id=None, parent_id=None
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/annotation_mutations.py:1459

    Port of CreateNote.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_AddAnnotation.
    require_authenticated(info)

    try:
        note, error = NoteService.create_note(
            info.context.user,
            document_id=from_global_id(document_id)[1],
            corpus_id=from_global_id(corpus_id)[1] if corpus_id else None,
            parent_id=from_global_id(parent_id)[1] if parent_id else None,
            title=title,
            content=content,
        )
        if error:
            return payload_cls(ok=False, message=error, obj=None)
        return payload_cls(ok=True, message="Note created successfully!", obj=note)

    except Exception as e:
        logger.error(f"Error creating note: {e}")
        return payload_cls(
            ok=False, message=f"Failed to create note: {str(e)}", obj=None
        )


def m_create_note(
    info: strawberry.Info,
    content: Annotated[
        str,
        strawberry.argument(name="content", description="Markdown content of the note"),
    ] = strawberry.UNSET,
    corpus_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="corpusId",
            description="Optional ID of the corpus this note is associated with",
        ),
    ] = strawberry.UNSET,
    document_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="documentId", description="ID of the document this note is for"
        ),
    ] = strawberry.UNSET,
    parent_id: Annotated[
        strawberry.ID | None,
        strawberry.argument(
            name="parentId",
            description="Optional ID of parent note for hierarchical notes",
        ),
    ] = strawberry.UNSET,
    title: Annotated[
        str, strawberry.argument(name="title", description="Title of the note")
    ] = strawberry.UNSET,
) -> CreateNote | None:
    kwargs = strip_unset(
        {
            "content": content,
            "corpus_id": corpus_id,
            "document_id": document_id,
            "parent_id": parent_id,
            "title": title,
        }
    )
    return _mutate_CreateNote(CreateNote, None, info, **kwargs)


MUTATION_FIELDS = {
    "add_annotation": strawberry.field(resolver=m_add_annotation, name="addAnnotation"),
    "add_url_annotation": strawberry.field(
        resolver=m_add_url_annotation,
        name="addUrlAnnotation",
        description="Create an annotation labelled ``OC_URL`` with a click-through URL.\n\nConvenience wrapper over ``AddAnnotation``: ensures the corpus has an\n``OC_URL`` label (creating it if absent) and stamps ``link_url`` on the\nresulting annotation so the frontend renders the highlighted text as a\nclickable hyperlink.",
    ),
    "add_country_annotation": strawberry.field(
        resolver=m_add_country_annotation,
        name="addCountryAnnotation",
        description="Create an annotation labelled ``OC_COUNTRY`` with offline-geocoded data.\n\nMirrors :class:`AddUrlAnnotation` but routes through the bundled\ngeocoding service (see :mod:`opencontractserver.utils.geocoding`).\n``country_hint`` is intentionally absent — the country lookup is\nself-disambiguating.",
    ),
    "add_state_annotation": strawberry.field(
        resolver=m_add_state_annotation,
        name="addStateAnnotation",
        description="Create an annotation labelled ``OC_STATE`` with offline-geocoded data.\n\n``country_hint`` narrows the candidate pool to a single country; today\nthe bundled state dataset is US-only, so the hint mostly exists as a\nforward-compatibility hook for when non-US first-level admin\ndivisions are added.",
    ),
    "add_city_annotation": strawberry.field(
        resolver=m_add_city_annotation,
        name="addCityAnnotation",
        description='Create an annotation labelled ``OC_CITY`` with offline-geocoded data.\n\n``country_hint`` / ``state_hint`` resolve via the same indexes the\nmain lookup uses, so any recognised form ("France" / "FR" / "Texas"\n/ "TX") works. Hints narrow the candidate pool BEFORE the\nexact / alias / fuzzy chain runs, so a hinted ambiguous string\n(e.g. "Paris" + state_hint="TX") prefers the right row even when\nmultiple rows are exact name matches.',
    ),
    "remove_annotation": strawberry.field(
        resolver=m_remove_annotation,
        name="removeAnnotation",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "update_annotation": strawberry.field(
        resolver=m_update_annotation, name="updateAnnotation"
    ),
    "add_doc_type_annotation": strawberry.field(
        resolver=m_add_doc_type_annotation,
        name="addDocTypeAnnotation",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "remove_doc_type_annotation": strawberry.field(
        resolver=m_remove_doc_type_annotation,
        name="removeDocTypeAnnotation",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "approve_annotation": strawberry.field(
        resolver=m_approve_annotation,
        name="approveAnnotation",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "reject_annotation": strawberry.field(
        resolver=m_reject_annotation,
        name="rejectAnnotation",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "add_relationship": strawberry.field(
        resolver=m_add_relationship,
        name="addRelationship",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "remove_relationship": strawberry.field(
        resolver=m_remove_relationship,
        name="removeRelationship",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "remove_relationships": strawberry.field(
        resolver=m_remove_relationships,
        name="removeRelationships",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "update_relationship": strawberry.field(
        resolver=m_update_relationship,
        name="updateRelationship",
        description="Update an existing relationship by adding or removing annotations\nfrom source or target sets.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "update_relationships": strawberry.field(
        resolver=m_update_relationships,
        name="updateRelationships",
        extensions=[RateLimited("WRITE_MEDIUM")],
    ),
    "update_note": strawberry.field(
        resolver=m_update_note,
        name="updateNote",
        description="Mutation to update a note's content, creating a new version in the process.\nOnly the note creator can update their notes.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "delete_note": strawberry.field(
        resolver=m_delete_note,
        name="deleteNote",
        description="Mutation to delete a note. Only the creator can delete their notes.",
    ),
    "create_note": strawberry.field(
        resolver=m_create_note,
        name="createNote",
        description="Mutation to create a new note for a document.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
}
