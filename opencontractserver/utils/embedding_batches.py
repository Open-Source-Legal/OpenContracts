"""Batch operations for the annotation and relationship embedding tasks."""

import logging
from typing import Any

from django.db import DatabaseError, transaction

from opencontractserver.annotations.models import Annotation, Embedding, Relationship
from opencontractserver.constants.search import DIM_TO_FIELD_MAP
from opencontractserver.documents.models import Document
from opencontractserver.worker_uploads.run_services import route_embedding

logger = logging.getLogger(__name__)


def unrouted_items(items: list[tuple[Any, str]]) -> list[tuple[Any, str]]:
    """Recheck ownership before inference, sharing the unbound-set lookup.

    Keep the existing routing path for every potentially bound object, including
    shared sets with ambiguous ownership and objects with a direct document.
    """
    sets = {
        obj.structural_set_id
        for obj, _ in items
        if isinstance(obj, (Annotation, Relationship))
        and not obj.document_id
        and obj.structural_set_id
    }
    bound = (
        set(
            Document.objects.filter(
                structural_annotation_set_id__in=sets, ingestion_run_id__isnull=False
            ).values_list("structural_annotation_set_id", flat=True)
        )
        if sets
        else set()
    )
    unbound = sets - bound
    return [
        (obj, text)
        for obj, text in items
        if (
            isinstance(obj, (Annotation, Relationship))
            and not obj.document_id
            and obj.structural_set_id in unbound
        )
        or not route_embedding(obj)
    ]


def bulk_store_vectors(chunk, vectors, path: str, configuration: str) -> bool:
    """Publish a homogeneous provider batch or defer to per-item storage.

    Partial unique indexes cannot be targeted by Django's update_conflicts.
    Lock existing rows in PK order, then insert and update in a savepoint.
    A concurrent insert or a bad row rolls back this chunk for individual
    upserts, preserving the task's existing per-item success accounting.
    """
    if not configuration or not chunk or len(chunk) != len(vectors):
        return False
    model = type(chunk[0][0])
    if model not in (Annotation, Relationship):
        return False
    parent = "annotation_id" if model is Annotation else "relationship_id"
    rows = {}
    for (obj, _), vector in zip(chunk, vectors):
        if type(obj) is not model or obj.pk in rows or not isinstance(vector, list):
            return False
        field = DIM_TO_FIELD_MAP.get(len(vector))
        if not field or obj.creator_id is None:
            return False
        rows[obj.pk] = Embedding(
            creator_id=obj.creator_id,
            embedder_path=path,
            configuration=configuration,
            **{parent: obj.pk, field: vector},
        )

    try:
        with transaction.atomic():
            existing = dict(
                Embedding.objects.select_for_update()
                .filter(embedder_path=path, **{f"{parent}__in": list(rows)})
                .order_by("pk")
                .values_list(parent, "pk")
            )
            inserts, updates = [], []
            for pk, row in sorted(rows.items()):
                if pk in existing:
                    row.pk = existing[pk]
                    updates.append(row)
                else:
                    inserts.append(row)
            if inserts:
                Embedding.objects.bulk_create(inserts)
            if updates:
                # Each configuration identifies a single model and dimension.
                # Clear sibling columns just like EmbeddingManager.store_embedding.
                count = Embedding.objects.bulk_update(
                    updates, [*DIM_TO_FIELD_MAP.values(), "configuration", "modified"]
                )
                if count != len(updates):
                    raise DatabaseError("Incomplete embedding batch update")
    except (DatabaseError, ValueError, TypeError):
        logger.warning("Retrying failed embedding batch as individual writes")
        return False
    return True
