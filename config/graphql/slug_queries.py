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

from typing import Annotated

import strawberry
from django.db.models.functions import Coalesce

from config.graphql._util import strip_unset
from config.graphql.corpus_queries import _corpus_count_subqueries
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.services import DocumentAddressService
from opencontractserver.shared.services.authorization import opened
from opencontractserver.shared.services.base import BaseService


def _resolve_Query_corpus_by_slugs(root, info, user_slug: str, corpus_slug: str):
    """PORT: /home/user/oc-graphene-ref/config/graphql/slug_queries.py:47

    Port of SlugQueryMixin.resolve_corpus_by_slugs
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Subquery

    User = get_user_model()
    try:
        owner = User.objects.get(slug=user_slug)
    except User.DoesNotExist:
        return None
    qs = BaseService.filter_visible(Corpus, info.context.user).filter(
        creator=owner, slug=corpus_slug
    )

    # Add count annotations for efficient documentCount/annotationCount
    # resolution without N+1 queries.
    documents, annotations = _corpus_count_subqueries(info.context.user)
    qs = qs.annotate(
        _document_count=Coalesce(Subquery(documents), 0),
        _annotation_count=annotations,
    )

    corpus = qs.first()
    if corpus is None:
        BaseService.none_of(
            Corpus.objects.filter(creator__slug=user_slug, slug=corpus_slug),
            info.context.user,
        )
    else:
        opened(info.context.user, Corpus, corpus.pk)
    return corpus


def q_corpus_by_slugs(
    info: strawberry.Info,
    user_slug: Annotated[str, strawberry.argument(name="userSlug")] = strawberry.UNSET,
    corpus_slug: Annotated[
        str, strawberry.argument(name="corpusSlug")
    ] = strawberry.UNSET,
) -> Annotated[CorpusType, strawberry.lazy("config.graphql.corpus_types")] | None:
    kwargs = strip_unset({"user_slug": user_slug, "corpus_slug": corpus_slug})
    return _resolve_Query_corpus_by_slugs(None, info, **kwargs)


def _resolve_Query_document_by_slugs(root, info, user_slug: str, document_slug: str):
    """PORT: /home/user/oc-graphene-ref/config/graphql/slug_queries.py:72

    Port of SlugQueryMixin.resolve_document_by_slugs
    """
    return DocumentAddressService.resolve(info.context.user, user_slug, document_slug)


def q_document_by_slugs(
    info: strawberry.Info,
    user_slug: Annotated[str, strawberry.argument(name="userSlug")] = strawberry.UNSET,
    document_slug: Annotated[
        str, strawberry.argument(name="documentSlug")
    ] = strawberry.UNSET,
) -> None | (Annotated[DocumentType, strawberry.lazy("config.graphql.document_types")]):
    kwargs = strip_unset({"user_slug": user_slug, "document_slug": document_slug})
    return _resolve_Query_document_by_slugs(None, info, **kwargs)


def _resolve_Query_document_in_corpus_by_slugs(
    root,
    info,
    user_slug: str,
    corpus_slug: str,
    document_slug: str,
    version_number: int | None = None,
    document_creator_slug: str | None = None,
):
    """PORT: /home/user/oc-graphene-ref/config/graphql/slug_queries.py:90

    Port of SlugQueryMixin.resolve_document_in_corpus_by_slugs
    """
    return DocumentAddressService.resolve(
        info.context.user,
        user_slug,
        document_slug,
        corpus_slug,
        version_number,
        document_creator_slug,
    )


def q_document_in_corpus_by_slugs(
    info: strawberry.Info,
    user_slug: Annotated[str, strawberry.argument(name="userSlug")] = strawberry.UNSET,
    corpus_slug: Annotated[
        str, strawberry.argument(name="corpusSlug")
    ] = strawberry.UNSET,
    document_slug: Annotated[
        str, strawberry.argument(name="documentSlug")
    ] = strawberry.UNSET,
    version_number: Annotated[
        int | None,
        strawberry.argument(
            name="versionNumber",
            description="Optional version number to resolve a specific historical version. When omitted, returns the current (latest) version.",
        ),
    ] = strawberry.UNSET,
    document_creator_slug: Annotated[
        str | None,
        strawberry.argument(
            name="documentCreatorSlug",
            description="Slug of the creator of the document. userSlug is that of the corpus's creator, and several people can add documents with the same slug to a corpus. When omitted, returns the oldest of them that the viewer can read.",
        ),
    ] = strawberry.UNSET,
) -> None | (Annotated[DocumentType, strawberry.lazy("config.graphql.document_types")]):
    kwargs = strip_unset(
        {
            "user_slug": user_slug,
            "corpus_slug": corpus_slug,
            "document_slug": document_slug,
            "version_number": version_number,
            "document_creator_slug": document_creator_slug,
        }
    )
    return _resolve_Query_document_in_corpus_by_slugs(None, info, **kwargs)


QUERY_FIELDS = {
    "corpus_by_slugs": strawberry.field(
        resolver=q_corpus_by_slugs, name="corpusBySlugs"
    ),
    "document_by_slugs": strawberry.field(
        resolver=q_document_by_slugs, name="documentBySlugs"
    ),
    "document_in_corpus_by_slugs": strawberry.field(
        resolver=q_document_in_corpus_by_slugs, name="documentInCorpusBySlugs"
    ),
}
