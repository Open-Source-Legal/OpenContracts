"""Corpus-scoped document lifecycle (soft-delete / restore / trash).

``DocumentLifecycleService`` owns the trash workflow for documents inside a
corpus: listing soft-deleted documents, soft-deleting, restoring, and
permanently deleting (individually or by emptying the whole trash). Each
lifecycle event creates an immutable :class:`DocumentPath` history node.

Split out of the former ``corpus_objs_service.py`` monolith — see
``docs/refactor_plans/2026-05-21-service-layer-phase2-corpus-services-plan.md``
(issue #1716, service-layer centralization Phase 2).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from django.db import IntegrityError, transaction
from django.db.models import QuerySet

from opencontractserver.constants.corpus_lifecycle import (
    BULK_SOFT_DELETE_CHUNK_SIZE,
)
from opencontractserver.corpuses.services.corpus_documents import (
    CorpusDocumentService,
)
from opencontractserver.corpuses.services.folder_rules import FolderRules
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.shared.services.authorization import corpuses as access
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document, DocumentPath
    from opencontractserver.users.models import User

logger = logging.getLogger(__name__)


class DocumentLifecycleService(BaseService):
    """Soft-delete / restore / permanent-delete for documents in a corpus.

    Listing the trash requires corpus READ and document READ, and emptying it
    covers the listed documents only. Soft-delete and permanent-delete require
    corpus DELETE; restore requires corpus UPDATE and document READ.

    The methods that end in ``_by_id`` are for a person who names the rows. One that they
    cannot read is missing.
    """

    NOT_FOUND = "Document or corpus not found, or you do not have permission."
    CORPUS_NOT_FOUND = "Corpus not found"

    @classmethod
    def _named(
        cls, user: User, document_pk: Any, corpus_pk: Any, action: PermissionTypes
    ) -> tuple[Document, Corpus] | None:
        """Both, if ``user`` can read them. ``action`` is what the audit trail needs."""
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import Document

        document = cls.get_or_none(Document, document_pk, user, wanted_for=action)
        if document is None:
            return None
        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        return None if corpus is None else (document, corpus)

    @classmethod
    def get_deleted_documents(
        cls,
        user: User,
        corpus_id: int,
    ) -> QuerySet[DocumentPath]:
        """
        Get soft-deleted documents for "trash" view.

        Returns DocumentPath records (not Documents) because we need
        the path metadata for restore operations.

        Args:
            user: Requesting user
            corpus_id: ID of corpus to get deleted documents from

        Returns:
            QuerySet of DocumentPath records with is_deleted=True

        Permissions:
            Requires corpus READ and, as for any history, document READ
        """
        return (
            access.readable_paths(user, corpus_id, history=True)
            .filter(is_current=True, is_deleted=True)
            .select_related("document", "folder", "document__creator")
            .order_by("-modified")
        )

    @classmethod
    def soft_delete_document(
        cls,
        user: User,
        document: Document,
        corpus: Corpus,
    ) -> tuple[bool, str]:
        """
        Soft-delete document (move to trash).

        Creates a new DocumentPath with ``is_deleted=True`` (every lifecycle
        event creates an immutable history node).

        Args:
            user: Deleting user
            document: Document to soft-delete
            corpus: Corpus context

        Returns:
            (success, error_message)

        Permissions:
            Requires corpus DELETE permission, and no wall around the document
        """
        # Permission check
        if cls.require_permission(corpus, user, PermissionTypes.DELETE):
            return (
                False,
                "Permission denied: You do not have delete access to this corpus",
            )

        # Validate document belongs to corpus
        if not CorpusDocumentService._may_file(user, document, corpus):
            return False, "Document does not belong to this corpus"

        # The one primitive that knows when a document stops being published.
        if not corpus.remove_document(document=document, user=user):
            return False, "Document has no active path in this corpus"

        logger.info(
            f"Soft-deleted document {document.id} in corpus {corpus.id} by user {user.id}"
        )
        return True, ""

    @classmethod
    def restore_document(
        cls,
        user: User,
        document_path: DocumentPath,
    ) -> tuple[bool, str]:
        """
        Restore soft-deleted document.

        Creates a new DocumentPath with ``is_deleted=False`` (immutable history node).

        Args:
            user: Restoring user
            document_path: The deleted DocumentPath to restore from

        Returns:
            (success, error_message)

        Permissions:
            Requires corpus UPDATE and document READ, so what can be restored
            is what ``get_deleted_documents`` lists
        """
        from opencontractserver.documents.models import Document, DocumentPath

        # Permission check
        document = document_path.document
        corpus = document_path.corpus
        allowed = not cls.require_permission(corpus, user, PermissionTypes.UPDATE)
        if allowed and not cls.user_has(document, user, PermissionTypes.READ):
            cls.not_found(user, Document, document.pk)
            allowed = False
        if not allowed:
            return (
                False,
                "You do not have permission to restore documents in this corpus",
            )

        # Validate path is deleted
        if not document_path.is_deleted:
            return False, "Document is not deleted"

        if not document_path.is_current:
            return False, "Document path is not current"

        from opencontractserver.corpuses.services.paths import CorpusPathService

        # disambiguate->insert is a TOCTOU: a concurrent claim on the freshly
        # chosen path trips ``unique_active_path_per_corpus``. Catch it (the
        # atomic block rolls back) and signal a retry instead of a raw 500.
        try:
            with transaction.atomic():
                # The original path may have been reused by a new document while
                # this one sat in the trash (the importer only blocks active,
                # non-deleted rows, so uploading to a soft-deleted path is allowed).
                # Restoring onto the original path would then violate
                # ``unique_active_path_per_corpus`` (an uncaught IntegrityError /
                # HTTP 500) or require clobbering the new occupant. Instead
                # disambiguate to a fresh unique path so BOTH documents survive —
                # the restored one comes back at e.g. ``/Report_1.pdf``.
                restore_path = CorpusPathService.disambiguate_path(
                    document_path.path, document_path.corpus
                )

                # Mark current deleted path as non-current
                document_path.is_current = False
                document_path.save()

                # Create new restored path (immutable history node)
                DocumentPath.objects.create(
                    document=document_path.document,
                    corpus=document_path.corpus,
                    creator=user,
                    folder=document_path.folder,
                    path=restore_path,
                    version_number=document_path.version_number,
                    parent=document_path,
                    is_deleted=False,
                    is_current=True,
                )
                # Trashing it took the flag away.
                if document_path.corpus.is_public:
                    Document.objects.filter(pk=document_path.document_id).update(
                        is_public=True
                    )
        except IntegrityError:
            return False, "Path was claimed concurrently; please retry"

        if restore_path != document_path.path:
            logger.info(
                "Restored document %s in corpus %s to disambiguated path %r "
                "(original path %r now occupied) by user %s",
                document_path.document_id,
                document_path.corpus_id,
                restore_path,
                document_path.path,
                user.id,
            )
        else:
            logger.info(
                "Restored document %s in corpus %s by user %s",
                document_path.document_id,
                document_path.corpus_id,
                user.id,
            )
        return True, ""

    @classmethod
    def restore_by_id(
        cls, user: User, document_pk: Any, corpus_pk: Any
    ) -> ServiceResult[Document]:
        """``restore_document`` for a document in the trash of a corpus."""
        from opencontractserver.documents.models import DocumentPath

        named = cls._named(user, document_pk, corpus_pk, PermissionTypes.UPDATE)
        if named is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        document, corpus = named
        trashed = (
            DocumentPath.objects.filter(
                document=document, corpus=corpus, is_deleted=True, is_current=True
            )
            .order_by("-created")
            .first()
        )
        if trashed is None:
            return ServiceResult.failure(
                "Document is not currently in a deleted state in this corpus."
            )
        _, error = cls.restore_document(user=user, document_path=trashed)
        if error:
            return ServiceResult.failure(error)
        return ServiceResult.success(document)

    @classmethod
    def permanently_delete_document(
        cls,
        user: User,
        document: Document,
        corpus: Corpus,
    ) -> tuple[bool, str]:
        """
        Permanently delete a soft-deleted document from corpus.

        This is IRREVERSIBLE and removes:
        - All DocumentPath history for the document in this corpus
        - User annotations (non-structural) on the document
        - Relationships involving those annotations
        - DocumentSummaryRevision records
        - The Document itself if no other corpus references it

        Args:
            user: User performing the deletion
            document: Document to permanently delete
            corpus: Corpus context

        Returns:
            (success, error_message)

        Permissions:
            Requires corpus DELETE permission
        """
        from opencontractserver.documents.versioning import permanently_delete_document

        # Permission check - same as soft delete
        if cls.require_permission(corpus, user, PermissionTypes.DELETE):
            return (
                False,
                "Permission denied: You do not have delete access to this corpus",
            )

        # Validate document belongs to corpus (has any path record)
        if not CorpusDocumentService._check_document_in_corpus(document, corpus):
            return False, "Document does not belong to this corpus"

        # Delegate to versioning module
        return permanently_delete_document(corpus, document, user)

    @classmethod
    def permanently_delete_by_id(
        cls, user: User, document_pk: Any, corpus_pk: Any
    ) -> ServiceResult[None]:
        """``permanently_delete_document`` for a document in the trash of a corpus."""
        named = cls._named(user, document_pk, corpus_pk, PermissionTypes.DELETE)
        if named is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        document, corpus = named
        deleted, error = cls.permanently_delete_document(
            user=user, document=document, corpus=corpus
        )
        return ServiceResult.success(None) if deleted else ServiceResult.failure(error)

    @classmethod
    def empty_trash(
        cls,
        user: User,
        corpus: Corpus,
    ) -> tuple[int, str]:
        """
        Permanently delete the documents that ``get_deleted_documents`` lists.

        Documents the user cannot read stay in the trash. The message says how
        many.

        Args:
            user: User performing the deletion
            corpus: Corpus to empty trash for

        Returns:
            (deleted_count, error_message)

        Permissions:
            Requires corpus DELETE and, for each document, READ
        """
        from opencontractserver.documents.models import DocumentPath
        from opencontractserver.documents.versioning import (
            permanently_delete_all_in_trash,
        )

        # Permission check
        if cls.require_permission(corpus, user, PermissionTypes.DELETE):
            return (
                0,
                "Permission denied: You do not have delete access to this corpus",
            )

        # Delegate to versioning module
        deleted_count, errors = permanently_delete_all_in_trash(corpus, user)

        listed = cls.get_deleted_documents(user, corpus.pk)
        unreadable = (
            DocumentPath.objects.filter(corpus=corpus, is_current=True, is_deleted=True)
            .exclude(pk__in=listed.values("pk"))
            .values("document")
            .distinct()
            .count()
        )
        if not errors and not unreadable:
            return deleted_count, ""

        message = f"Deleted {deleted_count} documents"
        if errors:
            message += f" with {len(errors)} errors: {'; '.join(errors[:3])}"
            if len(errors) > 3:
                message += f" (and {len(errors) - 3} more)"
        if unreadable:
            message += (
                f". {unreadable} document(s) stay in the trash because you cannot "
                "read them"
            )
        return deleted_count, message

    @classmethod
    def empty_trash_by_id(cls, user: User, corpus_pk: Any) -> tuple[int, str]:
        """``empty_trash``, for a corpus by its ID."""
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return 0, cls.CORPUS_NOT_FOUND
        return cls.empty_trash(user=user, corpus=corpus)

    @classmethod
    def empty_corpus(
        cls,
        user: User,
        corpus: Corpus,
    ) -> tuple[int, str]:
        """
        Move EVERY document in a corpus to Trash and remove ALL of its folders.

        This is the "empty everything" action: it resets the corpus back to an
        empty root in a single step. Documents are *soft-deleted* (they land in
        the trash and stay restorable until the trash is emptied), while the
        folder tree is hard-removed (folders are not versioned). It does NOT
        permanently delete anything — call :meth:`empty_trash` afterwards for
        that.

        Delegates the soft-delete to :meth:`bulk_soft_delete_documents`, the
        shared bulk-trash primitive (the batched counterpart of
        ``Corpus.remove_document``), so trashed documents get identical history
        nodes + signals and remain restorable.

        Args:
            user: User performing the operation
            corpus: Corpus to empty

        Returns:
            (trashed_count, error_message) — ``trashed_count`` is the number of
            documents moved to trash. ``error_message`` is empty on success.

        Permissions:
            Requires corpus DELETE permission
        """
        from opencontractserver.corpuses.models import CorpusFolder
        from opencontractserver.documents.models import DocumentPath

        # Permission check
        if cls.require_permission(corpus, user, PermissionTypes.DELETE):
            return (
                0,
                "Permission denied: You do not have delete access to this corpus",
            )

        if FolderRules.folder_that_has_to_stay(
            user, CorpusFolder.objects.filter(corpus=corpus), PermissionTypes.DELETE
        ):
            return 0, "Cannot empty the corpus: a folder in it has to be kept."

        with transaction.atomic():
            # Every document with an active, non-deleted path in the corpus
            # (root or any folder, including CAML articles) is in scope.
            doc_ids = list(
                DocumentPath.objects.live(corpus=corpus)
                .values_list("document_id", flat=True)
                .distinct()
            )

            # Batched soft-delete: a fixed handful of queries regardless of the
            # document count, replacing the old per-document ``remove_document``
            # loop that issued several queries each and held row locks for the
            # whole loop inside this single transaction — a multi-thousand-
            # document corpus could hit the DB statement/connection timeout
            # (issue #1951).
            trashed = cls.bulk_soft_delete_documents(corpus, doc_ids, user)

            # Remove the whole folder tree; the just-trashed paths' folder FK is
            # SET_NULL by this delete, so the trashed documents simply show no
            # original folder (consistent with a document trashed from root).
            CorpusFolder.objects.filter(corpus=corpus).delete()

        logger.info(
            "Emptied corpus %s: trashed %s document(s) and removed all folders "
            "by user %s",
            corpus.id,
            trashed,
            user.id,
        )
        return trashed, ""

    @classmethod
    def empty_corpus_by_id(cls, user: User, corpus_pk: Any) -> tuple[int, str]:
        """``empty_corpus``, for a corpus by its ID."""
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return 0, cls.CORPUS_NOT_FOUND
        return cls.empty_corpus(user=user, corpus=corpus)

    @classmethod
    def bulk_soft_delete_documents(
        cls,
        corpus: Corpus,
        document_ids: Iterable[int],
        user: User,
    ) -> int:
        """Bulk soft-delete (move to Trash) every active path of the given docs.

        This is the shared **bulk-trash primitive** behind
        :meth:`empty_corpus` and
        ``FolderCRUDService._trash_documents_in_subtree`` (folder cascade-delete)
        — the batched counterpart of ``Corpus.remove_document(document=...)``.
        For every active, non-deleted ``DocumentPath`` of the in-scope documents
        it:

        1. flips the current row to ``is_current=False`` (one bulk ``UPDATE``),
        2. inserts an immutable soft-delete history node
           (``is_deleted=True, is_current=True``, parented to the superseded
           row) via a single ``bulk_create``, then
        3. replays the ``post_save(created=True)`` signal for each new row — the
           same mechanism the bulk move/reconcile paths use — so the
           document-text embedding and ``Readme.CAML`` cache-refresh
           side-effects fire exactly as they do on the per-document path, and
        4. revokes ``is_public`` on documents no longer in any public corpus
           (the batched equivalent of ``Corpus.remove_document``'s tail).

        The query count no longer scales with the document count the way the
        old per-document loop's did (several statements *per document*); it is
        now ``O(document_count / BULK_SOFT_DELETE_CHUNK_SIZE)`` — a fixed
        handful of statements per chunk of active paths, not per document. For
        realistic corpus sizes this is a small, bounded number of statements,
        well clear of the statement/connection timeout the per-document loop
        risked on multi-thousand-document corpora (issue #1951). Restorability
        is unchanged: the history nodes are identical to those
        ``Corpus.remove_document`` produces, so trashed documents stay in the
        trash listing and remain restorable.

        Memory: bounded, not O(N). The active paths in scope are locked and
        loaded via keyset pagination (``pk``-ordered, page size
        ``BULK_SOFT_DELETE_CHUNK_SIZE`` from
        ``opencontractserver.constants.corpus_lifecycle``) rather than
        materialized in a single ``list(...)``, so peak Python-side memory for
        the locked-row working set is a fixed ceiling regardless of how many
        documents a caller (``empty_corpus``, folder cascade-delete) puts in
        scope (issue #2045; #1951 already closed the query-count blowup). The
        ``pk``-ascending order is preserved *across* chunks (each chunk's
        floor is the previous chunk's max ``pk``), so the deadlock-hygiene
        lock-acquisition order described below still holds globally, not just
        within one chunk. The ``is_public`` revocation tail (step 4) still
        runs once, over the full accumulated set of trashed document ids —
        it was already a single cheap query pair per invocation, independent
        of chunking.

        NOTE: This is an internal primitive that performs **no permission
        check** — callers (``empty_corpus``, folder cascade-delete) must already
        have verified corpus DELETE permission. It does not touch the folder
        tree; folder teardown stays with the caller.

        Args:
            corpus: Corpus the documents live in.
            document_ids: Documents whose active paths should be trashed. ALL
                active, non-deleted paths of each document in this corpus are
                soft-deleted (matching ``remove_document(document=...)``).
            user: User performing the operation (creator/audit on the new
                history nodes).

        Returns:
            Number of distinct documents moved to trash.
        """
        from opencontractserver.corpuses.services.paths import CorpusPathService
        from opencontractserver.documents.models import DocumentPath

        document_ids = list(document_ids)
        if not document_ids:
            return 0

        # Self-contained transaction so a standalone/test caller still gets
        # all-or-nothing semantics; when invoked from within a caller's
        # ``transaction.atomic()`` (empty_corpus, folder cascade-delete) this is
        # a cheap nested savepoint — matching ``Corpus.remove_document``'s own
        # self-contained design.
        with transaction.atomic():
            # Lock + load the active head paths in fixed-size chunks via
            # keyset ("seek") pagination on ``pk`` instead of materializing
            # every active path in one ``list(...)``. ``of=("self",)`` locks
            # only the DocumentPath rows (not the joined Document), and
            # ``select_related("document")`` caches ``document`` so the
            # replayed embedding signal (which reads ``instance.document``)
            # doesn't issue a query per row.
            #
            # ``order_by("pk")`` within each chunk, combined with the
            # strictly-increasing ``pk__gt=last_pk`` floor carried between
            # chunks, gives a deterministic, globally ascending
            # lock-acquisition order across the *whole* operation (deadlock
            # hygiene against concurrent sessions) — it is load-bearing, not
            # cosmetic.
            #
            # ``document_ids`` is a caller-supplied snapshot (e.g. empty_corpus's
            # ``values_list``); each chunk's locked SELECT re-validates active
            # state, so a document concurrently trashed/removed after the
            # snapshot is simply absent here (skipped, never double-trashed)
            # and one added after it is left alone — the same semantics as the
            # prior per-document loop.
            #
            # PERF/MEMORY: at most ``BULK_SOFT_DELETE_CHUNK_SIZE`` DocumentPath
            # rows (plus joined Document) are ever materialized at once, so
            # peak Python-side memory for this working set is a fixed ceiling
            # regardless of ``len(document_ids)`` (issue #2045).
            trashed_doc_ids: set[int] = set()
            last_pk = 0
            while True:
                chunk = list(
                    DocumentPath.objects.select_for_update(of=("self",))
                    .select_related("document")
                    .live(
                        corpus=corpus,
                        document_id__in=document_ids,
                        pk__gt=last_pk,
                    )
                    .order_by("pk")[:BULK_SOFT_DELETE_CHUNK_SIZE]
                )
                if not chunk:
                    break
                last_pk = chunk[-1].pk
                trashed_doc_ids.update(p.document_id for p in chunk)

                # 1) Supersede every current head in this chunk with a single
                #    UPDATE. This bulk ``.update()`` deliberately skips the
                #    per-row ``post_save(created=False)`` that
                #    ``remove_document``'s ``save(update_fields=["is_current"])``
                #    would fire — safe because every DocumentPath post_save
                #    receiver either early-returns on created=False or
                #    recomputes from the new head created in step 2 (see the
                #    superseded-rows INVARIANT on
                #    ``_dispatch_document_path_created_signals``).
                DocumentPath.objects.filter(pk__in=[p.pk for p in chunk]).update(
                    is_current=False
                )

                # 2) Insert this chunk's soft-delete successor nodes in a
                #    single bulk_create. Passing ``document=p.document`` /
                #    ``corpus=corpus`` keeps those related objects cached on
                #    the new rows for the signal replay below (no per-row
                #    dereference query). The fields mirror exactly what
                #    ``Corpus.remove_document`` writes for a soft delete.
                deleted_rows = [
                    DocumentPath(
                        document=p.document,
                        corpus=corpus,
                        folder_id=p.folder_id,
                        path=p.path,
                        version_number=p.version_number,
                        parent=p,
                        is_deleted=True,
                        is_current=True,
                        creator=user,
                    )
                    for p in chunk
                ]
                created = DocumentPath.objects.bulk_create(deleted_rows)

                # 3) bulk_create bypasses per-row post_save; replay it so the
                #    embedding + CAML-cache side-effects fire (same helper the
                #    bulk move/reconcile paths use), once per chunk. Both
                #    receivers defer their actual work via
                #    ``transaction.on_commit``, so dispatching here (before
                #    commit / before the step-4 revocation) is rollback-safe:
                #    if this atomic block rolls back, Django discards those
                #    on_commit callbacks and no embedding job runs for
                #    uncommitted rows.
                CorpusPathService._dispatch_document_path_created_signals(created)

            if not trashed_doc_ids:
                return 0

            # 4) As in ``Corpus.remove_document``. Runs once, after all chunks,
            #    so every document trashed above is already off its live path.
            if corpus.is_public:
                CorpusVisibilityService.retract_documents(trashed_doc_ids)

            # Defer the audit log to on_commit so it reports only durably
            # committed trashing (never a false "soft-deleted N" on a rolled-back
            # block) — the rollback-safety contract the signals above rely on.
            trashed_count = len(trashed_doc_ids)
            corpus_id, user_id = corpus.id, user.id
            transaction.on_commit(
                lambda: logger.info(
                    "Bulk soft-deleted %s document(s) in corpus %s by user %s",
                    trashed_count,
                    corpus_id,
                    user_id,
                )
            )
            return trashed_count


def _restores(user: Any, document: Document) -> bool:
    """In one of the corpuses that have it in the trash."""
    from opencontractserver.documents.models import DocumentPath

    paths = DocumentPath.objects.filter(
        document=document, is_current=True, is_deleted=True
    )
    return DocumentLifecycleService.user_has(
        document, user, PermissionTypes.READ
    ) and any(
        DocumentLifecycleService.user_has(path.corpus, user, PermissionTypes.UPDATE)
        for path in paths.select_related("corpus")
    )


also_decides(
    "documents.Document",
    "get it back from the trash of a corpus",
    "corpuses/services/lifecycle.py::restore_document",
    _restores,
)
