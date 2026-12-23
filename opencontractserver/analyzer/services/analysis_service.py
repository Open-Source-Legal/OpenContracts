"""Analysis read-service — visibility and permission queries for ``Analysis``.

Relocated from the former ``annotations/query_optimizer.py`` (where the
``AnalysisQueryOptimizer`` class was misfiled — ``Analysis`` is an
``analyzer`` concern, not an ``annotations`` one) into its correct app as
Phase 3 of the service-layer centralization roadmap — see
``docs/refactor_plans/2026-05-19-service-layer-centralization-design.md``.

Behaviour is preserved exactly — this is a relocation, not a rewrite.
"""

from typing import TYPE_CHECKING, Any, Optional

from django.db.models import QuerySet

from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.sources import (
    analysis_details,
)

if TYPE_CHECKING:
    from opencontractserver.analyzer.models import Analysis


class AnalysisService(BaseService):
    """
    Optimized queries for Analysis model with hybrid permission model.

    Permission model:
    - Analysis has its own permissions (can be shared independently)
    - BUT visibility requires corpus permissions too
    - Annotations within are filtered by document permissions
    """

    @classmethod
    def check_analysis_permission(
        cls, user, analysis_id: int, context: Optional[Any] = None
    ) -> tuple[bool, Optional["Analysis"]]:
        """
        Check if user can access an analysis.
        Returns (has_permission, analysis_object)

        Permission model:
        1. User must have permission on the analysis object itself
        2. AND user must have permission on the corpus

        Args:
            user: The requesting user
            analysis_id: The analysis ID to check
            context: Optional GraphQL context (``info.context``) threaded into
                ``user_can`` so Tier-2 request-scoped permission caching applies.
        """
        try:
            row = analysis_details(user).filter(pk=analysis_id).first()
        except (TypeError, ValueError, OverflowError):
            return False, None
        return row is not None, row

    @classmethod
    def get_visible_analyses(
        cls,
        user,
        corpus_id: Optional[int] = None,
        context: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get analyses visible to user based on:
        1. User has permission on analysis object
        2. User has READ permission on corpus

        Args:
            user: The requesting user
            corpus_id: Optional corpus ID to scope the query
            context: Optional GraphQL context (``info.context``) threaded into
                ``user_can`` so Tier-2 request-scoped permission caching applies.
        """
        qs = analysis_details(user, corpus_id)
        qs = (
            qs.select_related("analyzer", "analyzed_corpus", "creator")
            .prefetch_related("analyzed_documents")
            .distinct()
        )

        return qs

    @classmethod
    def get_analysis_annotations(
        cls, analysis: "Analysis", user, document_id: Optional[int] = None
    ) -> QuerySet:
        """
        Get annotations from an analysis, filtered by document permissions.
        """
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import Document
        from opencontractserver.feedback.services import UserFeedbackService

        # An analysis can reference annotations rooted in another private
        # source. Require both source visibility and independent document READ.
        documents = cls.filter_visible(Document, user, lightweight=True)
        if document_id is not None:
            documents = documents.filter(pk=document_id)
        else:
            documents = documents.filter(
                pk__in=analysis.analyzed_documents.values("pk")
            )
        qs = cls.filter_visible(Annotation, user).filter(
            analysis__in=analysis_details(user).filter(pk=analysis.pk),
            document__in=documents,
        )

        # Optimize query
        qs = (
            qs.select_related("annotation_label", "document", "corpus", "creator")
            .prefetch_related(UserFeedbackService.prefetch_visible(user))
            .distinct()
        )

        return qs
