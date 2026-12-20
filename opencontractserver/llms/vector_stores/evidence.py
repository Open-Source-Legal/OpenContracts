"""Resolve structural evidence to a concrete document in the search scope."""

from dataclasses import dataclass

from django.contrib.auth.models import AnonymousUser

from opencontractserver.documents.models import DocumentPath
from opencontractserver.llms.vector_stores.base_vector_store import BaseVectorStore
from opencontractserver.llms.vector_stores.core_vector_stores import (
    CoreAnnotationVectorStore,
    VectorSearchResult,
)
from opencontractserver.shared.services import BaseService


@dataclass(frozen=True)
class EvidenceSource:
    document_id: int
    title: str | None
    corpus_id: int | None
    version: int | None


def structural_sources(
    store: CoreAnnotationVectorStore, results: list[VectorSearchResult]
) -> dict[int, EvidenceSource]:
    """Map structural set IDs to visible copies in one lookup per page.

    Never modify the shared annotation, which can represent multiple copies.
    Keep the same deterministic choice as the annotation cards when several
    active paths refer to the same content.
    """
    ids = {
        r.annotation.structural_set_id
        for r in results
        if r.annotation.document_id is None and r.annotation.structural_set_id
    }
    if not ids or (store.corpus_id is None and store.document_id is None):
        return {}
    corpus_id = int(store.corpus_id) if store.corpus_id is not None else None
    copies = structural_copies(store, {(set_id, corpus_id) for set_id in ids})
    return {set_id: source for (set_id, _), source in copies.items()}


def structural_copies(
    store: BaseVectorStore, keys: set[tuple[int, int | None]]
) -> dict[tuple[int, int | None], EvidenceSource]:
    """Choose one eligible copy per (structural set, corpus) for a result page.

    A global page can include the same set bound to different corpora. Only
    unbound hits can use standalone documents. Break ties by slug, then PK.
    """
    if not keys:
        return {}
    user, invalid = store._resolve_user_sync()
    if invalid:
        return {}
    documents = BaseService.retrieval_documents(user or AnonymousUser(), **store._scope)
    sources: dict[tuple[int, int | None], EvidenceSource] = {}
    unbound = {set_id for set_id, corpus_id in keys if corpus_id is None}
    if unbound:
        copies = (
            documents.filter(structural_annotation_set_id__in=unbound)
            .order_by("slug", "pk")
            .values_list("structural_annotation_set_id", "pk", "title")
        )
        for set_id, doc_id, title in copies:
            sources.setdefault(
                (set_id, None), EvidenceSource(doc_id, title, None, None)
            )

    corpora = {corpus_id for _, corpus_id in keys if corpus_id is not None}
    if corpora:
        bound = {set_id for set_id, corpus_id in keys if corpus_id is not None}
        paths = (
            DocumentPath.objects.filter(
                corpus_id__in=corpora,
                is_deleted=False,
                is_current=True,
                document__in=documents.filter(structural_annotation_set_id__in=bound),
            )
            .order_by("document__slug", "document_id", "pk")
            .values_list(
                "document__structural_annotation_set_id",
                "corpus_id",
                "document_id",
                "document__title",
                "version_number",
            )
        )
        for set_id, corpus_id, doc_id, title, version in paths:
            if (set_id, corpus_id) in keys:
                sources.setdefault(
                    (set_id, corpus_id),
                    EvidenceSource(doc_id, title, corpus_id, version),
                )
    return sources
