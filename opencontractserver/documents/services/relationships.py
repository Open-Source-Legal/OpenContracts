"""Document relationship service — permission-aware ``DocumentRelationship`` queries
and changes.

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
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
)

from opencontractserver.enrichment.constants import DOC_REL_RUN_KEY
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization import one_of, went_without
from opencontractserver.shared.services.authorization.checked import checked
from opencontractserver.shared.services.authorization.labels import can_use_label
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.documents.models import DocumentRelationship

UNCHANGED: Any = object()


def _without_run(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    return {key: value for key, value in data.items() if key != DOC_REL_RUN_KEY}


class DocumentRelationshipService(BaseService):
    """Permission-aware queries for ``DocumentRelationship`` objects, and changes."""

    NOT_FOUND = "Document relationship not found"
    NOT_ALLOWED = "You don't have permission to %s this document relationship"
    CORPUS_NOT_FOUND = "Corpus not found"
    LABEL_NOT_FOUND = "Annotation label not found"
    LABEL_REQUIRED = "annotation_label_id is required for RELATIONSHIP type"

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
            active_paths,
        )

        filed = active_paths(OuterRef("corpus_id"))
        return queryset.filter(
            Q(
                corpus__isnull=True,
                source_document__is_current=True,
                target_document__is_current=True,
            )
            | (
                Q(Exists(filed.filter(document_id=OuterRef("source_document_id"))))
                & Q(Exists(filed.filter(document_id=OuterRef("target_document_id"))))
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

        # Eager load related objects (including nested creator FKs to avoid N+1)
        return checked(queryset, user).select_related(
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

    @classmethod
    def create(
        cls,
        user: Any,
        *,
        source_pk: Any,
        target_pk: Any,
        corpus_pk: Any,
        relationship_type: str,
        label_pk: Any = None,
        data: Any = None,
    ) -> "ServiceResult[DocumentRelationship]":
        """Link two documents of a corpus. That takes CREATE on both, and on the corpus.

        The label is one that ``user`` may put on something in the corpus. Notes can do
        without.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import (
            Document,
            DocumentPath,
            DocumentRelationship,
        )

        if error := cls._type_error(relationship_type):
            return ServiceResult.failure(error)
        if relationship_type == "RELATIONSHIP" and label_pk is None:
            return ServiceResult.failure(cls.LABEL_REQUIRED)
        create = PermissionTypes.CREATE
        corpus = cls.get_or_none(Corpus, corpus_pk, user, create)
        if corpus is None:
            return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
        source = cls.get_or_none(Document, source_pk, user, create)
        if source is None:
            return ServiceResult.failure("Source document not found")
        target = cls.get_or_none(Document, target_pk, user, create)
        if target is None:
            return ServiceResult.failure("Target document not found")
        # A document can have several paths in a corpus.
        paths = DocumentPath.objects.live(
            corpus_id=corpus.pk, document_id__in=[source.pk, target.pk]
        )
        if len(set(paths.values_list("document_id", flat=True))) != 2:
            return ServiceResult.failure("Both documents must be in the same corpus")
        if label_pk is not None and not can_use_label(user, corpus, label_pk):
            return ServiceResult.failure(cls.LABEL_NOT_FOUND)
        relationship = DocumentRelationship.objects.create(
            creator=user,
            source_document_id=source.pk,
            target_document_id=target.pk,
            relationship_type=relationship_type,
            annotation_label_id=label_pk,
            corpus_id=corpus.pk,
            data=cls.edited_data(data) or {},
        )
        return ServiceResult.success(relationship)

    @staticmethod
    def _type_error(relationship_type: str) -> str:
        """What is wrong with this type, or ``""``."""
        from opencontractserver.documents.models import DocumentRelationship

        valid_types = [
            value for value, _ in DocumentRelationship.RELATIONSHIP_TYPE_CHOICES
        ]
        if relationship_type in valid_types:
            return ""
        return f"Invalid relationship_type. Must be one of: {valid_types}"

    @classmethod
    def _to_change(
        cls, user: Any, relationship_pk: int, action: PermissionTypes
    ) -> "ServiceResult[DocumentRelationship]":
        """The relationship, if ``user`` may do this to it. Its readers hear why not."""
        relationship = cls.get_relationship_by_id(user, relationship_pk, action=action)
        if relationship is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if not cls.user_has_permission(user, relationship, action.value):
            return ServiceResult.failure(cls.NOT_ALLOWED % action.value.lower())
        return ServiceResult.success(relationship)

    @classmethod
    def update(
        cls,
        user: Any,
        relationship_pk: int,
        *,
        relationship_type: str | None = None,
        label_pk: Any = UNCHANGED,
        corpus_pk: Any = UNCHANGED,
        data: Any = None,
    ) -> "ServiceResult[DocumentRelationship]":
        """Change what is given. ``label_pk=None`` takes the label off.

        To move it, ``user`` needs UPDATE on the other corpus, which has to have both
        documents. The label has to be one for there.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.corpuses.services import CorpusDocumentService

        update = PermissionTypes.UPDATE
        found = cls._to_change(user, relationship_pk, update)
        relationship = found.value
        if relationship is None:
            return found
        if relationship_type is not None:
            if error := cls._type_error(relationship_type):
                return ServiceResult.failure(error)
            relationship.relationship_type = relationship_type
        if label_pk is not UNCHANGED:
            relationship.annotation_label_id = label_pk
        label_pk = relationship.annotation_label_id
        if relationship.relationship_type == "RELATIONSHIP" and not label_pk:
            return ServiceResult.failure(cls.LABEL_REQUIRED)
        if corpus_pk is None:
            return ServiceResult.failure(
                "Corpus is required for document relationships"
            )
        if corpus_pk is not UNCHANGED:
            corpus = cls.get_or_none(Corpus, corpus_pk, user, update)
            if corpus is None:
                return ServiceResult.failure(cls.CORPUS_NOT_FOUND)
            ends = [relationship.source_document_id, relationship.target_document_id]
            documents = CorpusDocumentService.get_corpus_documents(user, corpus)
            if documents.filter(pk__in=ends).count() != 2:
                return ServiceResult.failure(
                    "Both documents must be in the specified corpus"
                )
            relationship.corpus = corpus
        # Also for a label that stays: the other corpus may not have it.
        if label_pk and not can_use_label(user, relationship.corpus, label_pk):
            return ServiceResult.failure(cls.LABEL_NOT_FOUND)
        if data is not None:
            relationship.data = cls.edited_data(data, relationship)
        relationship.full_clean()
        relationship.save()
        return ServiceResult.success(relationship)

    @classmethod
    def delete(cls, user: Any, relationship_pk: int) -> ServiceResult[None]:
        """Delete a relationship. The documents stay as they are."""
        found = cls._to_change(user, relationship_pk, PermissionTypes.DELETE)
        if found.value is None:
            return ServiceResult.failure(found.error)
        found.value.delete()
        return ServiceResult.success(None)

    @classmethod
    def delete_all(cls, user: Any, relationship_pks: list[int]) -> ServiceResult[int]:
        """Delete all of these, or none. The value is how many were named."""
        from opencontractserver.documents.models import DocumentRelationship

        rows = cls.get_visible_relationships(user).filter(pk__in=relationship_pks)
        shown = {relationship.pk: relationship for relationship in rows}
        if hidden := {*relationship_pks} - shown.keys():
            went_without(user, DocumentRelationship, hidden)
            return ServiceResult.failure(cls.NOT_FOUND)
        for relationship in shown.values():
            if not cls.user_has_permission(user, relationship, "DELETE"):
                return ServiceResult.failure(cls.NOT_FOUND)
        DocumentRelationship.objects.filter(pk__in=relationship_pks).delete()
        return ServiceResult.success(len(relationship_pks))
