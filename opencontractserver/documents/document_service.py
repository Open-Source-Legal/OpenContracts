"""
DocumentService - Source of truth for document-level operations and permissioning.

Use this service for any operation where the *document* is the noun and corpus
context is incidental: creation, quota, validation, permissions, standalone
lookup. Operations that require corpus context (lifecycle within a corpus —
soft delete / restore / permanently delete, corpus-scoped lookup, folder
management, etc.) live on the segmented services in
:mod:`opencontractserver.corpuses.services`.

Key Design Principles
---------------------
1. DRY Permissions: Document-level permission checks live here once.
2. Transaction Safety: All mutations wrapped in transactions.
3. IDOR Protection: Consistent error semantics for not-found vs permission-denied.
4. Single Responsibility: Pure document operations; no corpus knowledge.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.constants.document_processing import OCTET_STREAM_MIME_TYPE
from opencontractserver.pipeline.registry import get_allowed_mime_types
from opencontractserver.shared.access_events import record_publication
from opencontractserver.shared.services.authorization import refused, went_without
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.documents.models import Document
    from opencontractserver.users.models import User

logger = logging.getLogger(__name__)


class DocumentService:
    """
    Centralized service for document-level operations and permissioning.

    Use this service for any operation where the *document* is the noun and
    corpus context is incidental: creation, quota, validation, permissions,
    standalone lookup. For corpus-scoped operations (give me documents in
    corpus X for user Y, lifecycle within a corpus, folder management),
    use the segmented services in :mod:`opencontractserver.corpuses.services`.

    Follows the QueryOptimizer pattern with static classmethod-based API.

    Usage::

        # Document creation
        doc, error = DocumentService.create_document(
            user, file_bytes, filename, title,
        )

    """

    # =========================================================================
    # DOCUMENT CREATION
    # =========================================================================

    @staticmethod
    def uploaded_by(user: User) -> QuerySet[Document]:
        """The documents and versions ``user`` added, whoever they belong to.

        A corpus's shared memory is stored as a document of the corpus owner,
        who neither uploaded it nor sees it among their documents.
        """
        from opencontractserver.documents.models import Document
        from opencontractserver.documents.services import DocumentVersionService

        added = DocumentVersionService.introducing_paths().filter(creator=user)
        return Document.objects.filter(
            Q(parent__isnull=True, creator=user)
            | Q(parent__isnull=False, pk__in=added.values("document_id")),
            memory_for_corpus__isnull=True,
        )

    @classmethod
    def count_toward_quota(cls, user: User) -> int:
        """How many documents count against the usage cap of ``user``."""
        return cls.uploaded_by(user).count()

    @classmethod
    def check_user_upload_quota(
        cls,
        user: User,
    ) -> tuple[bool, str]:
        """
        Check if user can create more documents based on usage caps.

        Args:
            user: User to check quota for

        Returns:
            (can_upload, error_message) - True if user can upload, error if not
        """
        if not user.is_usage_capped:
            return True, ""

        current_count = cls.count_toward_quota(user)
        cap = getattr(settings, "USAGE_CAPPED_USER_DOC_CAP_COUNT", 10)

        if current_count >= cap:
            return False, (
                f"Your usage is capped at {cap} documents. "
                f"Try deleting an existing document first or contact the admin "
                f"for a higher limit."
            )

        return True, ""

    @classmethod
    def validate_file_type(
        cls,
        file_bytes: bytes,
        filename: str = "",
    ) -> tuple[str | None, str]:
        """
        Validate and detect file MIME type.

        When a pre-parse file converter is configured and ``filename`` carries
        an extension in its enabled set, the upload is accepted for the
        convert-to-PDF ingest path even though the format has no native
        parser (see ``resolve_convertible_upload``).

        Args:
            file_bytes: Raw file bytes to analyze
            filename: Original filename (drives converter-extension matching;
                optional for backwards compatibility)

        Returns:
            (mime_type, error_message) - mime_type is None if validation fails
        """
        import filetype

        from opencontractserver.pipeline.utils import resolve_convertible_upload
        from opencontractserver.utils.files import is_plaintext_content

        kind = filetype.guess(file_bytes)
        sniffed_mime = kind.mime if kind is not None else None
        if sniffed_mime is None and is_plaintext_content(file_bytes):
            sniffed_mime = "text/plain"

        # Convertible uploads take precedence over the native allow-list —
        # e.g. RTF sniffs as plain text but must take the conversion path.
        convertible_type = resolve_convertible_upload(filename, sniffed_mime)
        if convertible_type is not None:
            return convertible_type, ""

        if sniffed_mime is None:
            return None, "Unable to determine file type"

        if sniffed_mime not in get_allowed_mime_types():
            return None, f"Unallowed filetype: {sniffed_mime}"

        return sniffed_mime, ""

    @classmethod
    def create_document(
        cls,
        user: User,
        file_bytes: bytes,
        filename: str,
        title: str,
        description: str = "",
        custom_meta: dict | None = None,
        is_public: bool = False,
        slug: str | None = None,
    ) -> tuple[Document | None, str]:
        """
        Create a standalone document (not attached to any corpus).

        This is the single entry point for creating documents outside of corpus context.
        Handles file type validation, usage quota checks, and permission setup.

        Args:
            user: Creating user
            file_bytes: Raw file bytes
            filename: Original filename
            title: Document title
            description: Document description
            custom_meta: Optional custom metadata dict
            is_public: Whether document should be public
            slug: Optional URL slug

        Returns:
            (document, error_message) - document is None if creation fails

        Note:
            To put it into a corpus, ``CorpusDocumentService.add_document_to_corpus``
            follows.
        """
        from django.core.files.base import ContentFile

        from opencontractserver.documents.models import Document

        # Check quota
        can_upload, quota_error = cls.check_user_upload_quota(user)
        if not can_upload:
            return None, quota_error

        # Validate file type
        mime_type, type_error = cls.validate_file_type(file_bytes, filename)
        if not mime_type:
            return None, type_error

        try:
            with transaction.atomic():
                # Create document based on file type. Text formats go to
                # txt_extract_file; native binary formats (PDF/Office, in the
                # allow-list) and convert-to-PDF uploads (recorded as
                # application/octet-stream by resolve_convertible_upload) go to
                # pdf_file. Any other MIME is rejected fail-closed — the
                # backstop that stops an un-vetted type (e.g. one slipped
                # through a patched validate_file_type) from silently landing
                # in storage.
                if mime_type in ["text/plain", "application/txt"]:
                    txt_file = ContentFile(file_bytes, name=filename)
                    document = Document.objects.create(
                        creator=user,
                        title=title,
                        description=description,
                        custom_meta=custom_meta or {},
                        txt_extract_file=txt_file,
                        backend_lock=True,
                        is_public=is_public,
                        file_type=mime_type,
                        slug=slug,
                    )
                elif (
                    mime_type in get_allowed_mime_types()
                    or mime_type == OCTET_STREAM_MIME_TYPE
                ):
                    pdf_file = ContentFile(file_bytes, name=filename)
                    document = Document.objects.create(
                        creator=user,
                        title=title,
                        description=description,
                        custom_meta=custom_meta or {},
                        pdf_file=pdf_file,
                        backend_lock=True,
                        is_public=is_public,
                        file_type=mime_type,
                        slug=slug,
                    )
                else:
                    return None, f"Unsupported file type: {mime_type}"

                if is_public:
                    record_publication(document)
                # Set permissions for creator
                set_permissions_for_obj_to_user(
                    user,
                    document,
                    [PermissionTypes.CRUD],
                )

                logger.info(
                    f"Created standalone document {document.id} "
                    f"(type={mime_type}) by user {user.id}"
                )

                return document, ""

        except Exception as e:
            logger.exception(f"Error creating document: {e}")
            return None, f"Error creating document: {e}"

    # =========================================================================
    # DOCUMENT LOOKUP
    # =========================================================================

    # =========================================================================
    # DOCUMENT PERMISSIONS
    # =========================================================================

    @classmethod
    @transaction.atomic
    def change_creator(cls, document: Document, creator: User) -> None:
        """Give ``document`` to ``creator``. Load it again before you check it. A slug
        that was changed on ``document`` is saved along, as the admin form needs.

        The versions that belonged to the same person go along, because the next one
        will belong to the creator of the first (``add_version``). That person loses
        what they were granted on any version: nothing tells the grants that came with
        the role from any that were meant to outlast it. The new creator needs none.

        Not part of ``save``: a job that loaded the document before the change and
        saves it afterwards would take all of its versions back.
        """
        from opencontractserver.documents.models import Document

        stored = Document.objects.values_list("version_tree_id", flat=True)
        tree = Document.objects.filter(version_tree_id=stored.get(pk=document.pk))
        locked = tree.select_for_update().order_by("pk")
        # This waits for an upload, and does not see the version that it adds.
        list(locked.values_list("pk"))
        versions = list(locked)
        former_id = next(v.creator_id for v in versions if v.pk == document.pk)
        if former_id == creator.pk:
            return
        # ``document`` first. It keeps its slug, and another version makes way.
        for version in sorted(versions, key=lambda v: v.pk != document.pk):
            if version.pk == document.pk:
                version.slug = document.slug
            if version.creator_id == former_id:
                version.creator = creator
                if Document.objects.filter(creator=creator, slug=version.slug).exists():
                    version.slug = ""  # ``save`` makes a new one.
                version.save(update_fields=["creator", "slug", "modified"])
            set_permissions_for_obj_to_user(former_id, version, [])

    @classmethod
    def delete_documents(cls, user: User, document_ids: Iterable[Any]) -> int:
        """Permanently delete those of the given documents that ``user`` may delete.

        Each one takes what deleting a single document takes: READ, DELETE and
        no lock held by someone else. An ethical wall or a legal hold overrides
        authorship and grants alike. A document filed in a corpus, now or in the
        past, stays: it leaves through the trash of that corpus. Deleting a
        document deletes the versions made from it, so one with a version that
        has to stay does too. So does one that is linked to a held document.
        Returns how many of the given documents were deleted, and nothing about
        the others: a missing document looks the same as a forbidden one.
        """
        from opencontractserver.documents.models import Document

        asked = {int(pk) for pk in document_ids}
        with transaction.atomic():
            deletable = cls.deletable(user, asked, lock=True)
            Document.objects.filter(pk__in=deletable).delete()
        went_without(user, Document, asked - deletable)
        return len(deletable)

    @staticmethod
    def deletable(user: User, asked: set[int], *, lock: bool = False) -> set[int]:
        """Those that ``delete_documents`` deletes. With ``lock`` none of them is filed or
        locked by somebody else before the transaction ends."""
        from opencontractserver.documents.models import Document, DocumentPath
        from opencontractserver.shared.db_utils import without_tree_walk

        # Each later version, and the one it was made from.
        made_from: dict[int, int] = {}
        found = asked
        while found:
            later = without_tree_walk(Document.objects.filter(parent_id__in=found))
            newer = dict(later.values_list("pk", "parent_id"))
            found = newer.keys() - made_from.keys()
            made_from.update(newer)

        rows = Document.objects.filter(
            ~Exists(DocumentPath.objects.filter(document_id=OuterRef("pk"))),
            Q(user_lock__isnull=True) | Q(user_lock_id=user.pk),
            pk__in=asked | made_from.keys(),
        )
        granted = without_tree_walk(
            BaseService.allowed(rows, user, PermissionTypes.DELETE)
        )
        if lock:
            granted = granted.select_for_update(of=("self",))
        held = {row.pk: row for row in granted}
        allowed = {
            pk
            for pk, row in held.items()
            if not BaseService.require_deletable(row, user)
        }
        if (asked | made_from.keys()) - held.keys():
            # One that is filed or locked is no question of rights.
            free = set(without_tree_walk(rows).values_list("pk", flat=True))
            for pk in free - held.keys():
                refused(user, Document, PermissionTypes.DELETE, pk=pk)
        staying = (asked | made_from.keys()) - allowed
        unchecked = list(staying)
        while unchecked:
            earlier = made_from.get(unchecked.pop())
            if earlier is not None and earlier not in staying:
                staying.add(earlier)
                unchecked.append(earlier)
        return asked - staying

    @classmethod
    def delete_document(cls, user: User, document: Document) -> None:
        """Delete one document by the rules of ``delete_documents``, or raise."""
        if not cls.delete_documents(user, [document.pk]):
            raise PermissionError(
                "This document cannot be deleted. It is filed in a corpus, or a "
                "later version of it has to stay."
            )

    @classmethod
    def retry_processing(cls, user: User, document_pk: Any) -> ServiceResult[Document]:
        """Queue a document again whose processing failed. That takes UPDATE.

        Whoever can only read it hears first whether there is anything to retry.
        """
        from opencontractserver.documents.models import (
            Document,
            DocumentProcessingStatus,
        )
        from opencontractserver.tasks.doc_tasks import retry_document_processing

        update = PermissionTypes.UPDATE
        document = BaseService.get_or_none(
            Document, document_pk, user, wanted_for=update
        )
        if document is None:
            return ServiceResult.failure("Document not found")
        if document.processing_status != DocumentProcessingStatus.FAILED:
            return ServiceResult.failure(
                "Document is not in a failed state and cannot be retried"
            )
        refusal = BaseService.require_permission(
            document,
            user,
            update,
            error_message=(
                "You don't have permission to retry processing for this document"
            ),
        )
        if refusal:
            return ServiceResult.failure(refusal)
        retry_document_processing.delay(user_id=user.id, doc_id=document.id)
        return ServiceResult.success(document)


also_decides(
    "documents.Document",
    "delete it for good, with its later versions",
    "documents/document_service.py::deletable",
    lambda user, document: bool(DocumentService.deletable(user, {document.pk})),
)
