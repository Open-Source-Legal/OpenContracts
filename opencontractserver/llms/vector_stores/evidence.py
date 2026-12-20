"""Resolve structural evidence to a concrete document in the search scope."""

from dataclasses import dataclass

from django.contrib.auth.models import AnonymousUser

from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document, DocumentPath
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
    user, invalid = store._resolve_user_sync()
    if invalid:
        return {}
    corpus_id = int(store.corpus_id) if store.corpus_id is not None else None
    document_id = int(store.document_id) if store.document_id is not None else None
    # Match vector retrieval's independent document grant. The annotation
    # card prefetch also accepts corpus-only access, so it can pick a different
    # copy than the one that made this hit eligible for retrieval.
    actor = user or AnonymousUser()
    documents = BaseService.filter_visible(Document, actor, lightweight=True).filter(
        structural_annotation_set_id__in=ids
    )
    if document_id is not None:
        documents = documents.filter(pk=document_id)
    if store.only_current_versions:
        documents = documents.filter(is_current=True)
    sources: dict[int, EvidenceSource] = {}
    if corpus_id is None:
        for doc in documents:
            sources[int(doc.structural_annotation_set_id)] = EvidenceSource(
                doc.pk, doc.title, None, None
            )
    else:
        paths = (
            DocumentPath.objects.filter(
                corpus_id=corpus_id,
                corpus__in=BaseService.filter_visible(Corpus, actor),
                is_deleted=False,
                is_current=True,
                document_id__in=documents.values_list("pk", flat=True),
            )
            .order_by("document__slug", "document_id", "pk")
            .values_list(
                "document__structural_annotation_set_id",
                "document_id",
                "document__title",
                "version_number",
            )
        )
        for set_id, doc_id, title, version in paths:
            sources.setdefault(
                set_id, EvidenceSource(doc_id, title, corpus_id, version)
            )
    return sources
