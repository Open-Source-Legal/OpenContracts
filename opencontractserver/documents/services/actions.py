"""Document actions service — extracts, analysis rows, and corpus actions.

``DocumentActionsService`` is the permission-aware entry point for
document-related actions. It follows the least-privilege model:

- Corpus READ covers active documents in that corpus.
- Each source also requires independent access.

Callers do not need to understand the permissioning system to retrieve
document-related objects — the service centralises that logic.

Migrated from ``documents/query_optimizer.py`` as Phase 4 of the
service-layer centralization roadmap — see
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

from typing import Any, Optional

from django.db.models import QuerySet

from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.annotations import parent_rights


class DocumentActionsService(BaseService):
    """Permission-aware queries for document-related actions."""

    @classmethod
    def get_document_actions(
        cls,
        user,
        document_id: int,
        corpus_id: Optional[int] = None,
        *,
        request: Optional[Any] = None,
    ) -> dict:
        """
        Get all actions/extracts/analyses for a document with proper permission filtering.

        This method follows the least-privilege model:
        1. Check document READ in the requested context.
        2. A supplied corpus must exist and be readable.
        3. Returns only objects the user has access to

        Args:
            user: The requesting user
            document_id: The document ID to get actions for
            corpus_id: Optional corpus ID to filter by
            request: Optional request object (``info.context``) threaded into
                ``user_can`` and downstream service helpers so the Tier-2
                request-scoped permission cache applies.

        Returns:
            dict with:
            - corpus_actions: list of CorpusAction objects
            - extracts: list of Extract objects
            - analysis_rows: list of DocumentAnalysisRow objects
        """
        from opencontractserver.analyzer.services import AnalysisService
        from opencontractserver.corpuses.models import CorpusAction
        from opencontractserver.documents.models import DocumentAnalysisRow
        from opencontractserver.extracts.services import ExtractService

        result: dict[str, list[Any]] = {
            "corpus_actions": [],
            "extracts": [],
            "analysis_rows": [],
        }

        if not parent_rights(user, document_id, corpus_id, request).read:
            return result

        # Get corpus actions (only if corpus is provided and accessible)
        if corpus_id is not None:
            result["corpus_actions"] = list(
                cls.filter_visible(CorpusAction, user).filter(corpus_id=corpus_id)
            )

        # Get extracts using ExtractService.
        # ``context=request`` (not ``request=request``) is intentional: the
        # service's ``get_visible_extracts`` signature still uses ``context=``
        # (carried over from the legacy ``ExtractQueryOptimizer`` API).
        visible_extracts = ExtractService.get_visible_extracts(
            user, corpus_id=corpus_id, context=request
        )
        # Filter to extracts that include this document
        result["extracts"] = list(visible_extracts.filter(documents=document_id))

        # Get analysis rows
        # Filter to analyses user can see, then get their rows for this document
        visible_analyses = AnalysisService.get_visible_analyses(
            user, corpus_id=corpus_id, context=request
        )
        result["analysis_rows"] = list(
            DocumentAnalysisRow.objects.filter(
                document_id=document_id, analysis__in=visible_analyses
            ).select_related("analysis", "analysis__analyzer")
        )

        return result

    @classmethod
    def get_corpus_actions_for_corpus(
        cls,
        user,
        corpus_id: int,
        *,
        request: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get all corpus actions for a corpus with permission filtering.

        Args:
            user: The requesting user
            corpus_id: The corpus ID
            request: Optional request object threaded into ``user_can`` so the
                Tier-2 request-scoped permission cache applies.

        Returns:
            QuerySet of CorpusAction objects
        """
        from opencontractserver.corpuses.models import Corpus, CorpusAction

        if cls.get_or_none(Corpus, corpus_id, user, request=request) is None:
            return CorpusAction.objects.none()
        return cls.filter_visible(CorpusAction, user).filter(corpus_id=corpus_id)

    @classmethod
    def get_extracts_for_document(
        cls,
        user,
        document_id: int,
        corpus_id: Optional[int] = None,
        *,
        request: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get extracts that include a specific document.

        Args:
            user: The requesting user
            document_id: The document ID
            corpus_id: Optional corpus to filter by
            request: Optional request object threaded into ``user_can`` and the
                extract optimizer so the Tier-2 permission cache applies.

        Returns:
            QuerySet of Extract objects
        """
        from opencontractserver.extracts.models import Extract
        from opencontractserver.extracts.services import ExtractService

        if not parent_rights(user, document_id, corpus_id, request).read:
            return Extract.objects.none()

        # Get visible extracts
        visible_extracts = ExtractService.get_visible_extracts(
            user, corpus_id=corpus_id, context=request
        )

        # Filter to those that include this document
        return visible_extracts.filter(documents=document_id)

    @classmethod
    def get_analysis_rows_for_document(
        cls,
        user,
        document_id: int,
        corpus_id: Optional[int] = None,
        *,
        request: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get analysis rows for a specific document.

        Args:
            user: The requesting user
            document_id: The document ID
            corpus_id: Optional corpus to filter by
            request: Optional request object threaded into ``user_can`` and the
                analysis optimizer so the Tier-2 permission cache applies.

        Returns:
            QuerySet of DocumentAnalysisRow objects
        """
        from opencontractserver.analyzer.services import AnalysisService
        from opencontractserver.documents.models import DocumentAnalysisRow

        if not parent_rights(user, document_id, corpus_id, request).read:
            return DocumentAnalysisRow.objects.none()

        # Get visible analyses
        visible_analyses = AnalysisService.get_visible_analyses(
            user, corpus_id=corpus_id, context=request
        )

        # Get rows for this document from visible analyses
        return DocumentAnalysisRow.objects.filter(
            document_id=document_id, analysis__in=visible_analyses
        ).select_related("analysis", "analysis__analyzer")
