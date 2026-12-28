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
        from opencontractserver.corpuses.models import CorpusAction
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

        result["analysis_rows"] = list(cls._analysis_rows(user, document_id, corpus_id))

        return result

    @staticmethod
    def _analysis_rows(user, document_id, corpus_id):
        from opencontractserver.documents.models import DocumentAnalysisRow
        from opencontractserver.shared.services.authorization.sources import (
            analysis_rows,
        )

        rows = DocumentAnalysisRow.objects.filter(
            document_id=document_id, analysis__isnull=False
        )
        return analysis_rows(rows, user, corpus_id=corpus_id).select_related(
            "analysis", "analysis__analyzer"
        )
