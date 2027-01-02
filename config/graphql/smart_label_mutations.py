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
from rest_framework.serializers import ValidationError

from config.graphql._util import strip_unset
from config.graphql.core.auth import require_authenticated
from config.graphql.core.mutations import format_validation_error
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.label_mutations import new_label
from config.graphql.ratelimits import RateLimited
from opencontractserver.corpuses.models import Corpus
from opencontractserver.corpuses.services.labels import CorpusLabelService
from opencontractserver.utils.ids import from_global_id

logger = logging.getLogger(__name__)


@strawberry.type(
    name="SmartLabelSearchOrCreateMutation",
    description="Smart mutation that handles label search and creation with automatic labelset management.\n\nThis mutation encapsulates the following logic:\n1. If no labelset exists for the corpus and createIfNotFound is true:\n   - Creates a new labelset\n   - Assigns it to the corpus\n   - Creates the label in the new labelset\n\n2. If labelset exists:\n   - Searches for existing labels matching the search term\n   - If matches found: returns the matching labels\n   - If no matches and createIfNotFound is true: creates the label\n   - If no matches and createIfNotFound is false: returns empty list",
)
class SmartLabelSearchOrCreateMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    labels: None | (
        list[
            None
            | (
                Annotated[
                    AnnotationLabelType,
                    strawberry.lazy("config.graphql.annotation_types"),
                ]
            )
        ]
    ) = strawberry.field(
        name="labels", description="List of matching or created labels", default=None
    )
    labelset: None | (
        Annotated[LabelSetType, strawberry.lazy("config.graphql.annotation_types")]
    ) = strawberry.field(
        name="labelset",
        description="The labelset (existing or newly created)",
        default=None,
    )
    labelset_created: bool | None = strawberry.field(
        name="labelsetCreated",
        description="Whether a new labelset was created",
        default=None,
    )
    label_created: bool | None = strawberry.field(
        name="labelCreated", description="Whether a new label was created", default=None
    )


register_type(
    "SmartLabelSearchOrCreateMutation", SmartLabelSearchOrCreateMutation, model=None
)


@strawberry.type(
    name="SmartLabelListMutation",
    description="Simplified mutation to get all available labels for a corpus with helpful status info.",
)
class SmartLabelListMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    labels: None | (
        list[
            None
            | (
                Annotated[
                    AnnotationLabelType,
                    strawberry.lazy("config.graphql.annotation_types"),
                ]
            )
        ]
    ) = strawberry.field(name="labels", default=None)
    has_labelset: bool | None = strawberry.field(name="hasLabelset", default=None)
    can_create_labels: bool | None = strawberry.field(
        name="canCreateLabels", default=None
    )


register_type("SmartLabelListMutation", SmartLabelListMutation, model=None)


def _mutate_SmartLabelSearchOrCreateMutation(
    payload_cls,
    root,
    info,
    corpus_id: str,
    search_term: str,
    label_type: str,
    color: str = "#1a75bc",
    description: str = "",
    icon: str = "tag",
    create_if_not_found: bool = False,
    labelset_title: str | None = None,
    labelset_description: str = "",
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/smart_label_mutations.py:94

    Port of SmartLabelSearchOrCreateMutation.mutate
    """
    # @login_required — inlined (mutate stub takes ``payload_cls`` first,
    # breaking the ``(root, info)`` convention core.auth expects).
    require_authenticated(info)
    user = info.context.user

    def failure(message):
        return payload_cls(
            ok=False,
            message=message,
            labels=[],
            labelset=None,
            labelset_created=False,
            label_created=False,
        )

    wanted = None
    if create_if_not_found:
        wanted = new_label(
            user,
            text=search_term,
            label_type=label_type,
            color=color,
            description=description,
            icon=icon,
        )
    try:
        found, error = CorpusLabelService.find_or_add(
            user,
            from_global_id(corpus_id)[1],
            text=search_term,
            label_type=label_type,
            new_label=wanted,
            set_title=labelset_title,
            set_description=labelset_description,
        )
    except ValidationError as invalid:
        return failure(format_validation_error(invalid))
    except Corpus.DoesNotExist:  # Somebody has deleted it meanwhile.
        error = CorpusLabelService.CORPUS_NOT_FOUND
    except Exception as e:
        logger.error(f"SmartLabelSearchOrCreateMutation error: {e}", exc_info=True)
        raise
    if error == CorpusLabelService.CORPUS_NOT_FOUND:
        return failure("Corpus not found or permission denied.")
    if error:
        return failure(error)

    if found.label_is_new:
        message = f"Created label '{found.labels[0].text}'"
        if found.set_is_new:
            message = (
                f"Created labelset '{found.label_set.title}' "
                f"and label '{found.labels[0].text}'"
            )
        logger.info(f"{message} for corpus {corpus_id}")
    elif found.labels:
        message = f"Found {len(found.labels)} matching label(s)"
    elif found.label_set:
        message = f"No labels found matching '{search_term}'"
    else:
        message = "No labelset configured for this corpus"
    return payload_cls(
        ok=True,
        message=message,
        labels=found.labels,
        labelset=found.label_set if found.can_read_set else None,
        labelset_created=found.set_is_new,
        label_created=found.label_is_new,
    )


def m_smart_label_search_or_create(
    info: strawberry.Info,
    color: Annotated[
        str | None,
        strawberry.argument(
            name="color", description="Color for new label (if created)"
        ),
    ] = "#1a75bc",
    corpus_id: Annotated[
        str,
        strawberry.argument(
            name="corpusId", description="ID of the corpus to work with"
        ),
    ] = strawberry.UNSET,
    create_if_not_found: Annotated[
        bool | None,
        strawberry.argument(
            name="createIfNotFound",
            description="Whether to create label/labelset if not found",
        ),
    ] = False,
    description: Annotated[
        str | None,
        strawberry.argument(
            name="description", description="Description for new label (if created)"
        ),
    ] = "",
    icon: Annotated[
        str | None,
        strawberry.argument(name="icon", description="Icon for new label (if created)"),
    ] = "tag",
    label_type: Annotated[
        str,
        strawberry.argument(
            name="labelType",
            description="The type of label (SPAN_LABEL, TOKEN_LABEL, etc.)",
        ),
    ] = strawberry.UNSET,
    labelset_description: Annotated[
        str | None,
        strawberry.argument(
            name="labelsetDescription",
            description="Description for new labelset (if created)",
        ),
    ] = "",
    labelset_title: Annotated[
        str | None,
        strawberry.argument(
            name="labelsetTitle",
            description="Title for new labelset (if created). Defaults to corpus title + ' Labels'",
        ),
    ] = strawberry.UNSET,
    search_term: Annotated[
        str,
        strawberry.argument(
            name="searchTerm", description="The label text to search for or create"
        ),
    ] = strawberry.UNSET,
) -> SmartLabelSearchOrCreateMutation | None:
    kwargs = strip_unset(
        {
            "color": color,
            "corpus_id": corpus_id,
            "create_if_not_found": create_if_not_found,
            "description": description,
            "icon": icon,
            "label_type": label_type,
            "labelset_description": labelset_description,
            "labelset_title": labelset_title,
            "search_term": search_term,
        }
    )
    return _mutate_SmartLabelSearchOrCreateMutation(
        SmartLabelSearchOrCreateMutation, None, info, **kwargs
    )


def _mutate_SmartLabelListMutation(
    payload_cls, root, info, corpus_id: str, label_type: str | None = None
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/smart_label_mutations.py:270

    Port of SmartLabelListMutation.mutate
    """
    # @login_required — inlined (mutate stub takes ``payload_cls`` first).
    require_authenticated(info)

    def failure(message):
        return payload_cls(
            ok=False,
            message=message,
            labels=[],
            has_labelset=False,
            can_create_labels=False,
        )

    try:
        offered, error = CorpusLabelService.list_offered(
            info.context.user, from_global_id(corpus_id)[1], label_type=label_type
        )
    except Exception as e:
        logger.error(f"SmartLabelListMutation error: {e}", exc_info=True)
        return failure(f"Error: {str(e)}")
    if error:
        return failure(error)
    if offered.labels is None:
        message = "No labelset configured for this corpus"
    else:
        message = f"Found {len(offered.labels)} label(s)"
    return payload_cls(
        ok=True,
        message=message,
        labels=offered.labels or [],
        has_labelset=offered.labels is not None,
        can_create_labels=offered.can_add,
    )


def m_smart_label_list(
    info: strawberry.Info,
    corpus_id: Annotated[
        str, strawberry.argument(name="corpusId", description="ID of the corpus")
    ] = strawberry.UNSET,
    label_type: Annotated[
        str | None,
        strawberry.argument(
            name="labelType", description="Optional filter by label type"
        ),
    ] = strawberry.UNSET,
) -> SmartLabelListMutation | None:
    kwargs = strip_unset({"corpus_id": corpus_id, "label_type": label_type})
    return _mutate_SmartLabelListMutation(SmartLabelListMutation, None, info, **kwargs)


MUTATION_FIELDS = {
    "smart_label_search_or_create": strawberry.field(
        resolver=m_smart_label_search_or_create,
        name="smartLabelSearchOrCreate",
        description="Smart mutation that handles label search and creation with automatic labelset management.\n\nThis mutation encapsulates the following logic:\n1. If no labelset exists for the corpus and createIfNotFound is true:\n   - Creates a new labelset\n   - Assigns it to the corpus\n   - Creates the label in the new labelset\n\n2. If labelset exists:\n   - Searches for existing labels matching the search term\n   - If matches found: returns the matching labels\n   - If no matches and createIfNotFound is true: creates the label\n   - If no matches and createIfNotFound is false: returns empty list",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
    "smart_label_list": strawberry.field(
        resolver=m_smart_label_list,
        name="smartLabelList",
        description="Simplified mutation to get all available labels for a corpus with helpful status info.",
        extensions=[RateLimited("WRITE_LIGHT")],
    ),
}
