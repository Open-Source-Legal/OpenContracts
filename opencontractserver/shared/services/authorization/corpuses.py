"""Access to current corpus contents and the boundary for publication."""

from django.core.exceptions import ValidationError

PUBLICATION_BLOCKED = (
    "Cannot publish this corpus. Remove or copy documents shared with another "
    "owner's private corpus before publishing."
)


def active_paths(corpus_id):
    from opencontractserver.documents.models import DocumentPath

    return DocumentPath.objects.filter(
        corpus_id=corpus_id, is_current=True, is_deleted=False
    )


def check_publication(corpus, *, lock=False):
    """Preflight before enqueue, then repeat under locks at the public transition."""
    from opencontractserver.documents.models import Document, DocumentPath

    ids = active_paths(corpus.pk).values("document_id")
    if lock:
        # The caller holds the corpus row. Lock shared records in a stable order
        # before examining other memberships or changing any document flag.
        ids = list(
            Document.objects.select_for_update()
            .filter(pk__in=ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    if (
        DocumentPath.objects.filter(
            document_id__in=ids,
            corpus__is_public=False,
            is_current=True,
            is_deleted=False,
        )
        .exclude(corpus_id=corpus.pk)
        .exclude(corpus__creator_id=corpus.creator_id)
        .exists()
    ):
        raise ValidationError(PUBLICATION_BLOCKED, code="shared_private_document")
    return ids
