"""Steps in the history of a file, one ``DocumentPath`` at a time. For building state in tests.

They ask nobody for permission and run no side effects. The application goes through
``DocumentLifecycleService`` and ``FolderDocumentService``, which do both.
"""

import logging
from typing import TYPE_CHECKING, Literal, Optional

from django.db import transaction

from opencontractserver.corpuses.models import Corpus, CorpusFolder
from opencontractserver.documents.models import Document, DocumentPath

if TYPE_CHECKING:
    from opencontractserver.users.models import User

logger = logging.getLogger(__name__)


def move_document(
    corpus: Corpus,
    old_path: str,
    new_path: str,
    user: "User",
    new_folder: "Optional[CorpusFolder] | Literal['UNSET']" = "UNSET",
) -> DocumentPath:
    """
    Move document - creates new DocumentPath, Document unchanged.

    Implements: Rules P1, P2, P3, P5 (no version increment on move)

    Note: new_folder defaults to 'UNSET' to distinguish between "keep current folder"
    and "explicitly set to None". Pass None explicitly to remove folder.
    """
    with transaction.atomic():
        current = (
            DocumentPath.objects.select_for_update()
            .live(corpus=corpus, path=old_path)
            .get()
        )

        # Apply Rule P3
        current.is_current = False
        current.save(update_fields=["is_current"])

        folder_to_use: Optional[CorpusFolder]
        if new_folder == "UNSET":
            # Not specified, keep current folder
            folder_to_use = current.folder
        elif isinstance(new_folder, str):
            # Defensive: assert is stripped under python -O so use a real raise
            raise TypeError(
                f"new_folder must be a CorpusFolder, None, or 'UNSET'; "
                f"got {new_folder!r}"
            )
        else:
            # Explicitly set (could be None or a folder)
            folder_to_use = new_folder

        # Apply Rules P1, P2
        new_path_record = DocumentPath.objects.create(
            document=current.document,  # Same content
            corpus=corpus,
            folder=folder_to_use,
            path=new_path,
            version_number=current.version_number,  # Rule P5 - no increment
            parent=current,  # Rule P2
            is_current=True,
            is_deleted=False,
            creator=user,
            ingestion_source=current.ingestion_source,
            external_id=current.external_id,
            ingestion_metadata=current.ingestion_metadata,
        )

        logger.info(
            f"Moved doc {current.document_id} in corpus {corpus.id}: "
            f"{old_path} → {new_path}"
        )

        return new_path_record


def delete_document(corpus: Corpus, path: str, user: "User") -> DocumentPath:
    """
    Soft delete - creates deleted DocumentPath.

    Implements: Rules P1, P2, P3, P5 (no version increment on delete)
    """
    with transaction.atomic():
        current = (
            DocumentPath.objects.select_for_update()
            .live(corpus=corpus, path=path)
            .get()
        )

        current.is_current = False
        current.save(update_fields=["is_current"])

        deleted_path = DocumentPath.objects.create(
            document=current.document,
            corpus=corpus,
            folder=current.folder,
            path=current.path,
            version_number=current.version_number,  # Rule P5
            parent=current,  # Rule P2
            is_deleted=True,  # Soft delete
            is_current=True,
            creator=user,
            ingestion_source=current.ingestion_source,
            external_id=current.external_id,
            ingestion_metadata=current.ingestion_metadata,
        )

        logger.info(
            f"Soft deleted doc {current.document_id} at {path} "
            f"in corpus {corpus.id}"
        )

        return deleted_path


def restore_document(corpus: Corpus, path: str, user: "User") -> DocumentPath:
    """
    Restore deleted document.

    Implements: Rules P1, P2, P3
    """
    from opencontractserver.corpuses.services.paths import CorpusPathService

    with transaction.atomic():
        deleted = DocumentPath.objects.select_for_update().get(
            corpus=corpus, path=path, is_current=True, is_deleted=True
        )

        # The original path may have been reused by a new document while this
        # one was in the trash. Restoring onto an occupied path would violate
        # ``unique_active_path_per_corpus``; disambiguate so both survive.
        #
        # TOCTOU: the select_for_update above locks only the deleted row, not
        # the active rows ``disambiguate_path`` reads. A concurrent import
        # landing on ``restore_path`` between this SELECT and the create below
        # loses the unique-active-path race and surfaces as an IntegrityError
        # (loud, not silent — matching the documented race note in
        # ``Corpus.add_document``). The ``lifecycle.restore_document`` wrapper
        # is the catch point for callers that need graceful degradation.
        restore_path = CorpusPathService.disambiguate_path(deleted.path, corpus)

        deleted.is_current = False
        deleted.save(update_fields=["is_current"])

        restored_path = DocumentPath.objects.create(
            document=deleted.document,
            corpus=corpus,
            folder=deleted.folder,
            path=restore_path,
            version_number=deleted.version_number,
            parent=deleted,
            is_deleted=False,  # Not deleted
            is_current=True,
            creator=user,
            ingestion_source=deleted.ingestion_source,
            external_id=deleted.external_id,
            ingestion_metadata=deleted.ingestion_metadata,
        )

        logger.info(
            f"Restored doc {deleted.document_id} at {path} " f"in corpus {corpus.id}"
        )

        return restored_path


def get_current_filesystem(corpus: Corpus):
    """
    Get current filesystem state for a corpus.

    Returns: QuerySet of active DocumentPath records

    Implements: Rule P3
    """
    return DocumentPath.objects.live(corpus=corpus).select_related("document", "folder")


def get_content_history(document: Document):
    """
    Traverse content tree upward to get version history.

    Returns: List of Documents from oldest to newest

    Implements: Rule C2 traversal
    """
    history = []
    current = document
    while current:
        history.append(current)
        current = current.parent
    return list(reversed(history))  # Oldest to newest


def get_path_history(document_path: DocumentPath):
    """
    Traverse path tree upward to get lifecycle history.

    Returns: List of dicts with path lifecycle events from oldest to newest

    Implements: Rule P2 traversal
    """

    def determine_action(node: DocumentPath, previous: DocumentPath | None) -> str:
        """Map the canonical ``DocumentPath.infer_action`` result onto this
        function's historical label set.

        Action *logic* lives in ``DocumentPath.infer_action`` (the single
        source of truth shared with the GraphQL resolvers); only the legacy
        label vocabulary differs here and is preserved for backward
        compatibility:

        * canonical ``IMPORTED`` -> ``"CREATED"``
        * canonical ``UPDATED`` is split back into ``"UPDATED"`` (the document
          actually changed) vs ``"UNKNOWN"`` (a no-op record whose path,
          folder, AND document all match the parent).
        * ``MOVED`` / ``DELETED`` / ``RESTORED`` pass through unchanged.
        """
        canonical = node.infer_action(previous)
        if canonical == DocumentPath.ACTION_IMPORTED:
            return "CREATED"
        if canonical == DocumentPath.ACTION_UPDATED:
            if previous is not None and node.document_id == previous.document_id:
                return "UNKNOWN"
            return "UPDATED"
        return canonical

    # Walk the parent chain once, caching each node so action inference reuses
    # the already-fetched predecessor instead of issuing a second query per
    # node.
    chain: list[DocumentPath] = []
    current = document_path
    while current:
        chain.append(current)
        current = current.parent

    history = []
    # ``chain`` is newest -> oldest; ``chain[idx + 1]`` is each node's parent.
    for idx, node in enumerate(chain):
        previous = chain[idx + 1] if idx + 1 < len(chain) else None
        history.append(
            {
                "id": node.id,
                "timestamp": node.created,
                "path": node.path,
                "folder_id": node.folder_id,
                "version": node.version_number,
                "deleted": node.is_deleted,
                "document_id": node.document_id,
                "action": determine_action(node, previous),
            }
        )

    return list(reversed(history))  # Oldest to newest


def get_filesystem_at_time(corpus: Corpus, timestamp):
    """
    Reconstruct filesystem at specific time (time-travel query).

    Returns: QuerySet of DocumentPath records representing filesystem state

    Implements: Time-travel capability using Rule P1 (temporal tree)
    """
    from django.db.models import OuterRef, Subquery

    # For each unique path, find the most recent DocumentPath before timestamp
    newest_before_time = (
        DocumentPath.objects.filter(
            corpus=corpus, created__lte=timestamp, path=OuterRef("path")
        )
        .order_by("-created")
        .values("id")[:1]
    )

    # Scope the OUTER query to this corpus too. The correlated subquery already
    # constrains results to corpus rows, but without ``corpus=corpus`` here the
    # outer query evaluates the subquery against every DocumentPath row in the
    # whole table (a full-table scan that grows with the global corpus count,
    # not this corpus's size).
    return (
        DocumentPath.objects.filter(corpus=corpus, id__in=Subquery(newest_before_time))
        .exclude(is_deleted=True)
        .select_related("document", "folder")
    )


def is_content_truly_deleted(document: Document, corpus: Corpus) -> bool:
    """
    Check if content is "truly deleted" (no active paths point to it).

    Implements: Rule Q1
    """
    return not DocumentPath.objects.live(document=document, corpus=corpus).exists()
