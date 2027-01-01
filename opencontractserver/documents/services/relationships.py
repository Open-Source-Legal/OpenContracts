"""Document relationship service — permission-aware ``DocumentRelationship`` queries.

``DocumentRelationship`` inherits permissions from ``source_document`` +
``target_document`` + ``corpus`` (same model as annotation Relationships).
This service provides centralized, permission-aware queries with proper
eager loading.

Permission Model:
- READ: Can read BOTH source and target documents (and corpus if set)
- CREATE: Can create on BOTH source and target documents (and corpus if set)
- UPDATE: Can update on BOTH source and target documents (and corpus if set)
- DELETE: Can delete on BOTH source and target documents (and corpus if set)

Formula: Effective Permission = MIN(source_doc_perm, target_doc_perm, corpus_perm)

Migrated from ``documents/query_optimizer.py`` as Phase 4 of the
service-layer centralization roadmap — see
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

from collections import defaultdict
from typing import TYPE_CHECKING, Any, Optional

from django.db.models import (
    BooleanField,
    Case,
    Count,
    F,
    Q,
    QuerySet,
    Value,
    When,
)

from opencontractserver.enrichment.constants import DOC_REL_RUN_KEY
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import one_of
from opencontractserver.shared.services.authorization.links import (
    document_link_writable,
)
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.documents.models import DocumentRelationship


def _without_run(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    return {key: value for key, value in data.items() if key != DOC_REL_RUN_KEY}


class DocumentRelationshipService(BaseService):
    """Permission-aware queries for ``DocumentRelationship`` objects."""

    @staticmethod
    def shown_data(relationship: "DocumentRelationship") -> Any:
        """``data`` without what the enrichment keeps there for itself."""
        return _without_run(relationship.data)

    @staticmethod
    def edited_data(data: Any, relationship: "DocumentRelationship | None" = None):
        """What to store when somebody sends ``data``, for a new relationship or this one.

        The enrichment finds the relationships that it made by its key, so that stays as
        it is and nobody else writes it.
        """
        data = _without_run(data)
        stored = relationship.data if relationship is not None else None
        if isinstance(data, dict) and isinstance(stored, dict):
            kept = {key: stored[key] for key in {DOC_REL_RUN_KEY} & stored.keys()}
            return {**data, **kept}
        return data

    @staticmethod
    def current_endpoints(queryset):
        """Both endpoints must be active in the relationship's own corpus."""
        from opencontractserver.shared.services.authorization.corpuses import (
            member_of_row_corpus,
        )

        return queryset.filter(
            Q(
                corpus__isnull=True,
                source_document__is_current=True,
                target_document__is_current=True,
            )
            | (
                member_of_row_corpus("source_document_id")
                & member_of_row_corpus("target_document_id")
            )
        )

    @classmethod
    def _readable_relationships(cls, user, include_historical):
        """Lists, lookups and counts start here."""
        from opencontractserver.documents.models import DocumentRelationship

        rows = cls.filter_visible(DocumentRelationship, user)
        return rows if include_historical else cls.current_endpoints(rows)

    @classmethod
    def get_relationship_counts_by_document(
        cls,
        user,
        corpus_id: Optional[int] = None,
        *,
        include_historical: bool = False,
    ) -> dict[int, int]:
        """
        Return a mapping ``{document_id: count}`` of visible relationships per
        document, computed in a single pair of aggregated SQL queries.

        This replaces the per-document ``.count()`` pattern in
        ``resolve_doc_relationship_count``, which produced N+1 query storms
        when resolving the count field for every document in a list view.

        Each ``DocumentRelationship`` contributes 1 to BOTH its source and
        target document's count.

        Args:
            user: The requesting user.
            corpus_id: Optional corpus filter (matches the resolver argument).
        """
        memo = request_memo("relationship counts by document")
        key = (getattr(user, "id", None), corpus_id or None, include_historical)
        if key in memo:
            return memo[key]

        qs = cls._readable_relationships(user, include_historical)
        if corpus_id:
            qs = qs.filter(corpus_id=corpus_id)

        counts: defaultdict[int, int] = defaultdict(int)
        for source_row in qs.values("source_document_id").annotate(c=Count("id")):
            counts[source_row["source_document_id"]] += source_row["c"]
        # Exclude self-referential rows from the target-side aggregation so a
        # relationship where source == target only contributes once. Without
        # this guard, such a row would be counted both as a source and as a
        # target for the same document.
        for row in (
            qs.exclude(source_document_id=F("target_document_id"))
            .values("target_document_id")
            .annotate(c=Count("id"))
        ):
            counts[row["target_document_id"]] += row["c"]

        # Materialise to a plain dict so callers can ``.get(key, 0)`` without
        # accidentally mutating the defaultdict.
        memo[key] = dict(counts)
        return memo[key]

    @classmethod
    def get_visible_relationships(
        cls,
        user,
        source_document_id: Optional[int] = None,
        target_document_id: Optional[int] = None,
        corpus_id: Optional[int] = None,
        relationship_type: Optional[str] = None,
        *,
        include_historical: bool = False,
    ) -> QuerySet:
        """
        Get DocumentRelationship objects visible to the user.

        Visibility requires READ permission on BOTH source and target documents,
        and on corpus if set.

        Args:
            user: The requesting user
            source_document_id: Optional filter by source document
            target_document_id: Optional filter by target document
            corpus_id: Optional filter by corpus
            relationship_type: Optional filter by type ("RELATIONSHIP" or "NOTES")

        Returns:
            QuerySet of DocumentRelationship objects with eager loading
        """
        queryset = cls._readable_relationships(user, include_historical)

        # Apply additional filters
        if source_document_id:
            queryset = queryset.filter(source_document_id=source_document_id)
        if target_document_id:
            queryset = queryset.filter(target_document_id=target_document_id)
        if corpus_id:
            queryset = queryset.filter(corpus_id=corpus_id)
        if relationship_type:
            queryset = queryset.filter(relationship_type=relationship_type)

        # The flags ``myPermissions`` reads, computed with the rows so that a list
        # needs no check per link.
        def flag(action):
            allowed = document_link_writable(user, action)
            return Case(
                When(allowed, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )

        queryset = queryset.annotate(
            _can_read=Value(True, output_field=BooleanField()),
            _can_create=flag(PermissionTypes.CREATE),
            _can_update=flag(PermissionTypes.UPDATE),
            _can_delete=flag(PermissionTypes.DELETE),
            _can_publish=Value(False, output_field=BooleanField()),
        )

        # Eager load related objects (including nested creator FKs to avoid N+1)
        return queryset.select_related(
            "source_document__creator",
            "target_document__creator",
            "annotation_label",
            "corpus__creator",
            "creator",
        )

    @classmethod
    def get_relationships_for_document(
        cls,
        user,
        document_id: int,
        corpus_id: Optional[int] = None,
        include_as_source: bool = True,
        include_as_target: bool = True,
        *,
        include_historical: bool = False,
    ) -> QuerySet:
        """
        Get all DocumentRelationship objects where a document is source or target.

        Args:
            user: The requesting user
            document_id: The document ID
            corpus_id: Optional corpus filter
            include_as_source: Include relationships where doc is source
            include_as_target: Include relationships where doc is target

        Returns:
            QuerySet of DocumentRelationship objects
        """
        from opencontractserver.documents.models import DocumentRelationship

        # Build filter for source/target
        q_filter = Q()
        if include_as_source:
            q_filter |= Q(source_document_id=document_id)
        if include_as_target:
            q_filter |= Q(target_document_id=document_id)

        if not q_filter:
            return DocumentRelationship.objects.none()

        # Use get_visible_relationships for permission filtering, then apply doc filter
        queryset = cls.get_visible_relationships(
            user,
            corpus_id=corpus_id,
            include_historical=include_historical,
        ).filter(q_filter)

        return queryset

    @classmethod
    def get_relationship_by_id(
        cls,
        user,
        relationship_id: int,
        *,
        action: PermissionTypes = PermissionTypes.READ,
    ) -> Optional["DocumentRelationship"]:
        """
        Get a single DocumentRelationship by ID with permission check.

        Args:
            user: The requesting user
            relationship_id: The relationship ID
            action: What it is looked up for, for the audit trail

        Returns:
            DocumentRelationship object or None if not found/not accessible
        """
        from opencontractserver.documents.models import DocumentRelationship

        rows = cls.get_visible_relationships(user)
        if action == PermissionTypes.READ:
            return rows.filter(pk=relationship_id).first()
        # Nobody changes one whose documents have left the corpus.
        current = cls.current_endpoints(DocumentRelationship.objects.all())
        return one_of(rows, relationship_id, user, action, among=current)

    @classmethod
    def user_has_permission(
        cls,
        user,
        doc_relationship: "DocumentRelationship",
        permission_type: str,
    ) -> bool:
        """
        Check if user has a specific permission on a DocumentRelationship.

        Permission is inherited from source_document + target_document + corpus.
        User must have the permission on BOTH documents AND corpus (if set).

        Args:
            user: The requesting user
            doc_relationship: The DocumentRelationship object
            permission_type: One of 'READ', 'CREATE', 'UPDATE', 'DELETE'

        Returns:
            True if user has permission, False otherwise. A refusal is recorded.
        """
        action = PermissionTypes.__members__.get(permission_type.upper())
        return action is not None and not cls.require_permission(
            doc_relationship, user, action
        )
