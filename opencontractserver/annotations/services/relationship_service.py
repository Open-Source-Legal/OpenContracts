"""Annotation relationship queries using the shared parent and source policies."""

from typing import Optional

from django.db.models import (
    Count,
    Prefetch,
    Q,
    QuerySet,
)

from opencontractserver.annotations.services.annotation_service import (
    AnnotationService,
)
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.annotation_rights import (
    project_rights,
)
from opencontractserver.shared.services.authorization.annotations import (
    corpus_rows,
    document_rows,
)
from opencontractserver.shared.services.authorization.sources import (
    extract_annotation_ids,
    source_visible,
)


class RelationshipService(BaseService):
    """
    Optimized relationship queries without caching.

    Permission model:
    - Uses same document+corpus permission model as annotations
    - Active membership can supply READ within a readable corpus.
    - Inherited READ never supplies an independent write grant.
    """

    @classmethod
    def get_document_relationships(
        cls,
        document_id: int,
        user,
        corpus_id: Optional[int] = None,
        analysis_id: Optional[int] = None,
        pages: Optional[list[int]] = None,
        structural: Optional[bool] = None,
        extract_id: Optional[int] = None,
        strict_extract_mode: bool = False,
    ) -> QuerySet:
        """
        Get relationships with optimized prefetching.
        Permissions are computed at document+corpus level.

        IMPORTANT: Returns relationships from BOTH:
        1. Direct document relationships (document FK) - corpus-specific relationships
        2. Structural relationships via document's structural_annotation_set (structural_set FK) - shared relationships

        The request-level caches in
        ``AnnotationService._compute_effective_permissions`` /
        ``_get_document_for_request`` are shared with the annotation resolver
        in the same GraphQL operation.
        """
        from opencontractserver.annotations.models import Relationship

        # Use unified permission check from AnnotationService.
        rights = AnnotationService._compute_effective_permissions(
            user, document_id, corpus_id
        )

        if not rights.read:
            return Relationship.objects.none()

        # Fetch document via the request cache (same instance as the annotation
        # resolver uses, when both run in the same GraphQL request).
        document = AnnotationService._get_document_for_request(document_id)
        if document is None:
            return Relationship.objects.none()
        # READ on both does not mean that the document is in the corpus.
        if corpus_id and not AnnotationService._is_filed_in(
            document_id, corpus_id, current=document.is_current
        ):
            return Relationship.objects.none()

        qs = document_rows(
            Relationship,
            document,
            corpus_id,
            user,
            structural=structural,
            analysis_id=analysis_id,
        )

        # Use the same endpoint scope for filters and returned edges. This
        # preserves shared structural rows and excludes private source data.
        visible_annotations = AnnotationService.get_document_annotations(
            document_id,
            user,
            corpus_id=corpus_id,
            analysis_id=analysis_id,
            check_current_version=document.is_current,
        )
        if pages:
            on_pages = visible_annotations.filter(page__in=pages)
            qs = qs.filter(
                Q(source_annotations__in=on_pages) | Q(target_annotations__in=on_pages)
            ).distinct()

        if extract_id is not None:
            datacell_annotation_ids = visible_annotations.filter(
                pk__in=extract_annotation_ids(user, extract_id, document_id)
            ).values("pk")
            if strict_extract_mode:
                # Both source and target must be in extract
                qs = qs.filter(
                    source_annotations__id__in=datacell_annotation_ids,
                    target_annotations__id__in=datacell_annotation_ids,
                )
            else:
                # Either source or target in extract
                qs = qs.filter(
                    Q(source_annotations__id__in=datacell_annotation_ids)
                    | Q(target_annotations__id__in=datacell_annotation_ids)
                )

        endpoints = [
            Prefetch(field, queryset=visible_annotations)
            for field in ("source_annotations", "target_annotations")
        ]

        # Optimize with prefetches and annotate with computed permissions
        qs = (
            qs.select_related("relationship_label", "creator")
            .prefetch_related(*endpoints)
            .annotate(
                **project_rights(
                    user,
                    *rights,
                    live=document.is_current or not corpus_id,
                    model=Relationship,
                )
            )
            .distinct()
        )

        return qs

    @classmethod
    def get_relationship_summary(cls, document_id: int, corpus_id: int, user) -> dict:
        """
        Get relationship counts by type.
        """
        from opencontractserver.annotations.models import Relationship

        # Use unified permission check
        can_read, _, _, _, _ = AnnotationService._compute_effective_permissions(
            user, document_id, corpus_id
        )

        if not can_read or not AnnotationService._is_filed_in(
            document_id, corpus_id, current=False
        ):
            return {"total": 0, "by_type": {}}

        # Counts and label names of rows from a private analysis or extract stay out,
        # as the rows do.
        summary = (
            Relationship.objects.filter(
                source_visible(user), document_id=document_id, corpus_id=corpus_id
            )
            .values("relationship_label__text")
            .annotate(count=Count("id"))
        )

        result = {
            "total": sum(item["count"] for item in summary),
            "by_type": {
                item["relationship_label__text"]: item["count"]
                for item in summary
                if item["relationship_label__text"]
            },
        }

        return result

    @classmethod
    def get_corpus_relationships(
        cls,
        corpus_id: int,
        user,
        structural: Optional[bool] = None,
    ) -> QuerySet:
        """Corpus-wide relationships visible to ``user``.

        Mirrors ``AnnotationService.get_corpus_annotations`` scoping: includes
        corpus-FK relationships, relationships on visible corpus documents, and
        structural relationships linked via those documents' structural sets.

        Corpus READ supplies access to current member documents.
        Separate analysis and extract restrictions still apply.
        """
        from opencontractserver.annotations.models import Annotation, Relationship

        qs = corpus_rows(Relationship, user, corpus_id)
        if structural is not None:
            qs = qs.filter(structural=structural)
        # Returned edges use the same scope as the rows. A readable
        # relationship must not carry the text of an endpoint that its
        # reader cannot see, such as a private analysis result.
        endpoints = corpus_rows(Annotation, user, corpus_id)
        return qs.prefetch_related(
            Prefetch("source_annotations", queryset=endpoints),
            Prefetch("target_annotations", queryset=endpoints),
        ).distinct()
