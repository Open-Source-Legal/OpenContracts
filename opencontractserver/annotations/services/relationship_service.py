"""Relationships between annotations: queries using the shared parent and source policies,
and changing them.
"""

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from django.db import transaction
from django.db.models import (
    Count,
    Exists,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
)

from opencontractserver.annotations.services.annotation_service import (
    AnnotationService,
)
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.annotations import (
    corpus_rows,
    document_rows,
    rows_in_corpus,
    valid_endpoints,
)
from opencontractserver.shared.services.authorization.corpuses import (
    documents_open_in,
)
from opencontractserver.shared.services.authorization.labels import can_use_label
from opencontractserver.shared.services.authorization.sources import (
    extract_annotation_ids,
)
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.annotations.models import Relationship

logger = logging.getLogger(__name__)


class RelationshipEdit(NamedTuple):
    """What a relationship is to be. Its document and corpus are those that it has."""

    pk: int
    label_pk: int
    corpus_pk: int
    document_pk: int
    source_pks: list[int]
    target_pks: list[int]


def _links(field: str, annotations: QuerySet) -> Q:
    """Relationships with one of ``annotations`` at this end, each of them once."""
    from opencontractserver.annotations.models import Relationship

    ends = getattr(Relationship, field).through.objects.filter(
        relationship_id=OuterRef("pk"), annotation__in=annotations.values("pk")
    )
    return Q(Exists(ends))


class RelationshipService(BaseService):
    """
    Optimized relationship queries without caching.

    Permission model:
    - Uses same document+corpus permission model as annotations
    - Active membership can supply READ within a readable corpus.
    - Inherited READ never supplies an independent write grant.

    The ends of a relationship are annotations on its document (``valid_endpoints``).
    """

    NOT_FOUND = "Relationship not found or you do not have permission to access it"
    PLACE_NOT_FOUND = (
        "Relationship target(s) not found or you do not have permission "
        "to create a relationship here."
    )
    NOT_CREATED = "Error creating relationship."

    @classmethod
    def create(
        cls,
        user: Any,
        *,
        corpus_pk: int,
        document_pk: int,
        label_pk: int,
        source_pks: list[int],
        target_pks: list[int],
    ) -> "ServiceResult[Relationship]":
        """Link annotations. It takes what adding one takes (``place_for``)."""
        from opencontractserver.annotations.models import Relationship

        place = AnnotationService.place_for(
            user, corpus_pk, document_pk, label_pk=label_pk
        )
        if place is None or not valid_endpoints(user, *place, source_pks + target_pks):
            return ServiceResult.failure(cls.PLACE_NOT_FOUND)
        try:
            with transaction.atomic():
                relationship = Relationship.objects.create(
                    creator=user,
                    relationship_label_id=label_pk,
                    corpus_id=corpus_pk,
                    document_id=document_pk,
                )
                relationship.target_annotations.set(target_pks)
                relationship.source_annotations.set(source_pks)
        except Exception:
            # What the database says about it is for the log only.
            logger.exception("Error creating relationship")
            return ServiceResult.failure(cls.NOT_CREATED)
        return ServiceResult.success(relationship)

    @classmethod
    def change_ends(
        cls,
        user: Any,
        relationship_pk: Any,
        *,
        add_sources: Iterable[Any] = (),
        add_targets: Iterable[Any] = (),
        remove_sources: Iterable[Any] = (),
        remove_targets: Iterable[Any] = (),
    ) -> "ServiceResult[Relationship]":
        """Add annotations to either end and take others away, by their IDs.

        Raises ``ValueError`` for an ID that is no number.
        """
        from opencontractserver.annotations.models import Relationship

        relationship = cls.get_or_none(
            Relationship, relationship_pk, user, PermissionTypes.UPDATE
        )
        if relationship is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        new_sources, new_targets, old_sources, old_targets = (
            {int(pk) for pk in pks}
            for pks in (add_sources, add_targets, remove_sources, remove_targets)
        )
        if not valid_endpoints(
            user,
            relationship.document,
            relationship.corpus,
            new_sources | new_targets | old_sources | old_targets,
        ):
            return ServiceResult.failure(cls.NOT_FOUND)
        with transaction.atomic():
            relationship.source_annotations.add(*new_sources)
            relationship.target_annotations.add(*new_targets)
            relationship.source_annotations.remove(*old_sources)
            relationship.target_annotations.remove(*old_targets)
            relationship.save()
        return ServiceResult.success(relationship)

    @classmethod
    def edit_all(
        cls, user: Any, edits: Iterable[RelationshipEdit | None]
    ) -> ServiceResult[None]:
        """Carry out all of ``edits``, or none of them. ``None`` is one that names nothing.

        A relationship stays on its document and in its corpus.
        """
        found = []
        for edit in edits:
            if edit is None or (relationship := cls._editable(user, edit)) is None:
                return ServiceResult.failure(cls.NOT_FOUND)
            found.append((relationship, edit))
        with transaction.atomic():
            for relationship, edit in found:
                relationship.relationship_label_id = edit.label_pk
                relationship.save()
                relationship.target_annotations.set(edit.target_pks)
                relationship.source_annotations.set(edit.source_pks)
        return ServiceResult.success(None)

    @classmethod
    def _editable(cls, user: Any, edit: RelationshipEdit) -> "Relationship | None":
        """The relationship, if ``user`` may make this of it."""
        from opencontractserver.annotations.models import Relationship

        relationship = cls.get_or_none(Relationship, edit.pk, user)
        if (
            relationship is None
            or relationship.document_id != edit.document_pk
            or relationship.corpus_id != edit.corpus_pk
            or cls.require_permission(relationship, user, PermissionTypes.UPDATE)
            or (
                edit.label_pk != relationship.relationship_label_id
                and not can_use_label(user, relationship.corpus, edit.label_pk)
            )
            or not valid_endpoints(
                user,
                relationship.document,
                relationship.corpus,
                edit.source_pks + edit.target_pks,
            )
        ):
            return None
        return relationship

    @classmethod
    def delete(cls, user: Any, relationship_pk: Any) -> ServiceResult[None]:
        """Delete a relationship, unless it has to stay. Its ends remain."""
        from opencontractserver.annotations.models import Relationship

        relationship = cls.get_or_none(
            Relationship, relationship_pk, user, PermissionTypes.DELETE
        )
        if relationship is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if kept := cls.require_deletable(relationship, user):
            return ServiceResult.failure(kept)
        relationship.delete()
        return ServiceResult.success(None)

    @classmethod
    def delete_all(cls, user: Any, relationship_pks: list[Any]) -> ServiceResult[None]:
        """``delete`` for all of them, or none."""
        from opencontractserver.annotations.models import Relationship

        relationships = cls.get_all_or_none(
            Relationship, relationship_pks, user, PermissionTypes.DELETE
        )
        if relationships is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if kept := cls.require_all_deletable(relationships, user):
            return ServiceResult.failure(kept)
        relationships.delete()
        return ServiceResult.success(None)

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
                _links("source_annotations", on_pages)
                | _links("target_annotations", on_pages)
            )

        if extract_id is not None:
            quoted = visible_annotations.filter(
                pk__in=extract_annotation_ids(user, extract_id, document_id)
            )
            at_source = _links("source_annotations", quoted)
            at_target = _links("target_annotations", quoted)
            qs = qs.filter(
                at_source & at_target if strict_extract_mode else at_source | at_target
            )

        endpoints = [
            Prefetch(field, queryset=visible_annotations)
            for field in ("source_annotations", "target_annotations")
        ]

        return (
            qs.select_related("relationship_label", "creator")
            .prefetch_related(*endpoints)
            .order_by("pk")
        )

    @classmethod
    def get_relationship_summary(cls, document_id: int, corpus_id: int, user) -> dict:
        """
        Count the relationships of this corpus on the document by type, as far as the
        lists show them to ``user``. Those of analyses count, and parser output does not.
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

        document = documents_open_in(user, corpus_id).filter(pk=document_id)
        summary = (
            rows_in_corpus(Relationship, user, corpus_id, document)
            .filter(corpus_id=corpus_id)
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
        )
