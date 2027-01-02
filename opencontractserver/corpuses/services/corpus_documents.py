"""Document-in-corpus operations for the corpus service layer.

``CorpusDocumentService`` is the source of truth for corpus-scoped document
access: membership checks, corpus-scoped document reads, and document-in-corpus
writes (upload / add / remove).

Use get_corpus_documents for ordinary corpus views. Operations requiring
independent document access use get_corpus_documents_visible_to_user.

Split out of the former ``corpus_objs_service.py`` monolith — see
``docs/refactor_plans/2026-05-21-service-layer-phase2-corpus-services-plan.md``
(issue #1716, service-layer centralization Phase 2).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.constants.discovery import MAX_AMBIGUOUS_DOCUMENTS_LISTED
from opencontractserver.shared.services.authorization import corpuses as access
from opencontractserver.shared.services.authorization import ethical_walls
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import is_creator
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.shared.slug_utils import (
    ambiguous_slug_message,
    format_document_address,
    parse_document_address,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus, CorpusFolder
    from opencontractserver.documents.models import Document
    from opencontractserver.users.models import User
    from opencontractserver.users.types import UserOrAnonymous

logger = logging.getLogger(__name__)


class CorpusDocumentService(BaseService):
    """Corpus-scoped document access, membership, and document-in-corpus writes.

    All read methods enforce corpus READ as the gate; all write methods
    enforce corpus UPDATE. See the module docstring for the two deliberate
    ``get_corpus_documents`` / ``get_corpus_documents_visible_to_user``
    read semantics.
    """

    @classmethod
    def can_open(cls, user: UserOrAnonymous, document: Document) -> bool:
        """READ on the document itself, or on a corpus that has it now."""
        from opencontractserver.documents.models import Document, DocumentPath

        # The paths of this document only. PostgreSQL does not see by itself that the
        # others make no difference.
        paths = DocumentPath.objects.filter(document=document)
        here = access.readable_paths(user, among=paths).values("document_id")
        shown = Q(pk__in=here) | cls.by_own_rights(Document, user)
        return Document.objects.filter(shown, pk=document.pk).exists()

    @classmethod
    def _check_document_in_corpus(
        cls,
        document: Document,
        corpus: Corpus,
    ) -> bool:
        """
        Verify that a document belongs to a corpus.

        **NO PERMISSION CHECK.** This method is a raw membership query
        against ``DocumentPath`` — it does NOT verify that the caller can
        see the corpus or the document. Callers MUST gate corpus READ
        (typically via ``CorpusDocumentService.get_corpus_documents(...)``,
        ``Corpus.objects.visible_to_user(...).get(pk=...)``, or an
        equivalent ``user_can(... READ)`` check) BEFORE calling this.

        Used as a low-level post-condition inside service methods that
        have already enforced READ. The leading underscore marks the
        method as service-internal — new resolvers should reach for
        ``get_corpus_documents`` (which gates corpus READ for you)
        instead.

        Args:
            document: The document to check
            corpus: The corpus to check membership in

        Returns:
            True if document belongs to corpus, False otherwise
        """
        from opencontractserver.documents.models import DocumentPath

        # Check DocumentPath (source of truth for corpus membership)
        return DocumentPath.objects.filter(
            document=document,
            corpus=corpus,
        ).exists()

    @classmethod
    def _may_file(cls, user: User, document: Document, corpus: Corpus) -> bool:
        """``_check_document_in_corpus`` for whoever moves, renames or trashes it.

        That changes the corpus, and the caller asks for the right to. A wall around
        the document keeps them from it, and they get the answer for a document that the
        corpus does not have, as for many documents at once.
        """
        from opencontractserver.documents.models import Document

        if ethical_walls.walled(user, document, PermissionTypes.READ):
            cls.went_without(user, Document, [document.pk])
            return False
        return cls._check_document_in_corpus(document, corpus)

    @classmethod
    def _build_corpus_documents_queryset(
        cls,
        corpus: Corpus,
        *,
        include_deleted: bool = False,
        include_caml: bool = False,
    ) -> QuerySet[Document]:
        """Single source of truth for the corpus → document path query.

        Centralises the join across ``DocumentPath`` so the soft-delete
        and CAML toggles compose cleanly. The pre-fix split where
        ``include_deleted=True`` used a hand-written ``DocumentPath``
        filter and ``include_deleted=False`` delegated to
        ``Corpus._get_active_documents`` would have drifted the moment
        one branch added (e.g.) ``select_related`` or refined the CAML
        exclusion — and pre-fix, the True branch silently bypassed CAML
        filtering altogether.

        Reserved for use by service methods that have already checked
        corpus READ. No permission gate here — the caller owns that.
        """

        from opencontractserver.constants.document_processing import (
            MARKDOWN_MIME_TYPE,
        )
        from opencontractserver.documents.models import Document, DocumentPath

        path_qs = DocumentPath.objects.filter(corpus=corpus, is_current=True)
        if not include_deleted:
            path_qs = path_qs.filter(is_deleted=False)

        doc_ids = path_qs.values_list("document_id", flat=True)
        qs = Document.objects.filter(pk__in=doc_ids)
        if not include_caml:
            qs = qs.exclude(file_type=MARKDOWN_MIME_TYPE)
        return qs

    @staticmethod
    def with_readme_caml_doc(qs: QuerySet[Corpus]) -> QuerySet[Corpus]:
        """Return ``qs`` with ``readme_caml_document`` prefetched.

        Apply on every queryset where ``mdDescription`` or
        ``readmeCamlDocument`` may be selected so the resolver does not
        issue a per-row Document fetch. See spec §4.5 at
        ``docs/superpowers/specs/2026-05-27-canonical-caml-description-refactor-design.md``.

        The GraphQL resolver layer wires this into the corpus list/single
        entry points; tasks 5–6 below add those call sites.
        """
        return qs.select_related("readme_caml_document")

    @classmethod
    def get_corpus_documents(
        cls,
        user: UserOrAnonymous,
        corpus: Corpus,
        include_deleted: bool = False,
        include_caml: bool = False,
    ) -> QuerySet[Document]:
        """
        Get all documents in a corpus.

        Args:
            user: Requesting user
            corpus: Corpus to get documents from
            include_deleted: Whether to include soft-deleted documents
            include_caml: Whether to include CAML / markdown documents.
                Defaults to False so extractors, analyzers, and other
                downstream consumers skip CAML articles by default —
                mirroring ``Corpus._get_active_documents`` so the two
                surfaces stay aligned regardless of which branch the
                caller takes.

        Returns:
            QuerySet of documents (empty if no access)

        Permissions:
            Requires corpus READ permission (corpus-as-gate semantic: if the
            user has corpus READ, every document with an active path in that
            corpus is returned).

        See Also:
            :meth:`get_corpus_documents_visible_to_user` for the
            MIN-permission variant that additionally hides documents the
            user cannot see at the document level.
        """
        from opencontractserver.documents.models import Document

        if cls.require_permission(corpus, user, PermissionTypes.READ):
            return Document.objects.none()

        # Corpus READ stands in for document READ here (corpus-as-gate), but
        # not past a wall around the document itself.
        return cls._build_corpus_documents_queryset(
            corpus,
            include_deleted=include_deleted,
            include_caml=include_caml,
        ).filter(ethical_walls.fence(Document, user))

    @classmethod
    def get_corpus_documents_visible_to_user(
        cls,
        user: UserOrAnonymous,
        corpus: Corpus,
        include_deleted: bool = False,
        include_caml: bool = False,
    ) -> QuerySet[Document]:
        """
        Get the documents in a corpus under the MIN-permission semantic.

        Unlike :meth:`get_corpus_documents` (corpus-as-gate: corpus READ
        unlocks every document in the corpus), this method additionally
        intersects the corpus document set with
        ``Document.objects.visible_to_user`` so a document is returned only
        when the user can see it at BOTH levels::

            Effective Permission = MIN(document_permission, corpus_permission)

        Use this only for operations requiring independent document access,
        such as selecting inputs for processing. Ordinary in-corpus views use
        get_corpus_documents.

        Args:
            user: Requesting user
            corpus: Corpus to get documents from
            include_deleted: Whether to include soft-deleted documents
            include_caml: Whether to include CAML / markdown documents
                (see :meth:`get_corpus_documents` for the default rationale)

        Returns:
            QuerySet of documents the user can see at both the corpus and
            the document level (empty if the user lacks corpus READ).

        Permissions:
            Requires corpus READ permission AND, per document, document-level
            READ (creator / ``is_public`` / object-permission grant). IDOR-safe: a
            user without corpus READ gets an empty queryset, indistinguishable
            from an empty corpus.
        """
        from opencontractserver.documents.models import Document

        if cls.require_permission(corpus, user, PermissionTypes.READ):
            return Document.objects.none()

        # Corpus READ confirmed (the corpus side of MIN). Now intersect with
        # the document-level visibility set (the document side of MIN) so
        # private documents do not leak through a readable corpus.
        corpus_doc_ids = cls._build_corpus_documents_queryset(
            corpus,
            include_deleted=include_deleted,
            include_caml=include_caml,
        ).values_list("pk", flat=True)

        return cls.filter_visible(Document, user).filter(pk__in=corpus_doc_ids)

    @classmethod
    def get_corpus_document_by_slug(
        cls,
        user: UserOrAnonymous,
        corpus: Corpus,
        slug: str,
        include_deleted: bool = False,
        creator_slug: str | None = None,
    ) -> Document:
        """
        Single corpus-scoped document lookup by slug.

        A slug is unique per creator, and several people can add documents to a
        corpus, so only ``creator_slug`` and ``slug`` together always name one.

        Args:
            user: Requesting user
            corpus: Corpus to look up in
            slug: Document slug
            include_deleted: Whether to consider soft-deleted documents
            creator_slug: Slug of the creator of the document, not of the corpus.
                Empty means anyone

        Returns:
            The matching Document.

        Raises:
            Document.DoesNotExist: If the slug is not in the corpus, the
                user lacks corpus READ, or no document matches. The same
                exception fires for all three cases — IDOR-safe.
            Document.MultipleObjectsReturned: If ``creator_slug`` was left out and
                several documents match. None is preferred, also not the user's
                own: they would get another document than the one they saw listed.
                The message names each, and none that the user cannot read.
        """
        from opencontractserver.documents.models import Document

        documents = cls.get_corpus_documents(
            user=user,
            corpus=corpus,
            include_deleted=include_deleted,
        )
        meant = {"slug": slug}
        if creator_slug:
            meant["creator__slug"] = creator_slug
        # One more than an error lists, to tell whether there are others.
        found = list(
            documents.filter(**meant)
            .select_related("creator")
            .order_by("creator__slug")[: MAX_AMBIGUOUS_DOCUMENTS_LISTED + 1]
        )
        if not found:
            filed = corpus.document_paths.filter(is_current=True)
            if not include_deleted:
                filed = filed.filter(is_deleted=False)
            named = Document.objects.filter(pk__in=filed.values("document_id"), **meant)
            cls.not_found(user, named)
            raise Document.DoesNotExist("Document matching query does not exist.")
        if len(found) > 1:
            raise Document.MultipleObjectsReturned(
                ambiguous_slug_message(
                    f"Several documents in this corpus share the slug '{slug}'",
                    creator_field="document_creator_slug",
                    form="document_creator_slug:document_slug",
                    addresses=[
                        format_document_address(slug, document.creator.slug)
                        for document in found
                    ],
                    limit=MAX_AMBIGUOUS_DOCUMENTS_LISTED,
                )
            )
        cls.opened(user, Document, found[0].pk)
        return found[0]

    @classmethod
    def get_corpus_document_by_address(
        cls, user: UserOrAnonymous, corpus: Corpus, document_address: str
    ) -> Document:
        """``get_corpus_document_by_slug`` for ``{creator_slug}:{document_slug}``."""
        slug, creator_slug = parse_document_address(document_address)
        return cls.get_corpus_document_by_slug(
            user, corpus, slug, creator_slug=creator_slug
        )

    @classmethod
    def get_addressed_documents(
        cls, user: UserOrAnonymous, corpus: Corpus, limit: int
    ) -> list[tuple[Document, str]]:
        """The first documents of ``get_corpus_documents``, each with its address.

        That is the shortest one that names the document to ``user`` there: its slug,
        with the creator before it where ``user`` can read another document that shares
        the slug. One query finds both, so two documents never get the same address.
        """
        documents = cls.get_corpus_documents(user, corpus)
        others = documents.filter(slug=OuterRef("slug")).exclude(pk=OuterRef("pk"))
        rows = (
            documents.select_related("creator")
            .annotate(shares_slug=Exists(others))
            .order_by("pk")[:limit]
        )
        return [
            (
                document,
                format_document_address(
                    str(document.slug),
                    document.creator.slug if document.shares_slug else None,
                ),
            )
            for document in rows
        ]

    @classmethod
    def get_corpus_caml_articles(
        cls,
        user: UserOrAnonymous,
        corpus: Corpus,
    ) -> QuerySet[Document]:
        """
        Get the CAML article of a corpus, as a queryset of at most one row.

        The article is the Markdown document at the path ``"Readme.CAML"``
        (``CAML_ARTICLE_DOCUMENT_PATH_Q``). A document that only has the
        same title is an ordinary one. The plural return shape mirrors
        :meth:`get_corpus_documents` so future multi-article designs do
        not require a signature change.

        Narrows :meth:`get_corpus_documents`, so access and the
        ``DocumentPath`` join stay consistent with the rest of the
        corpus-scoped read surface.

        Args:
            user: Requesting user.
            corpus: Corpus to look up CAML articles in.

        Returns:
            QuerySet of ``Document`` rows matching the CAML article
            shape. Empty if the user lacks corpus READ or the corpus
            has no CAML article — IDOR-safe (no distinction between
            "no permission" and "no article").

        Permissions:
            Requires corpus READ permission. Mirrors
            :meth:`get_corpus_documents`' corpus-as-gate semantic.
        """
        from opencontractserver.corpuses.models import CAML_ARTICLE_DOCUMENT_PATH_Q
        from opencontractserver.documents.models import DocumentPath

        articles = DocumentPath.objects.live(corpus=corpus).filter(
            CAML_ARTICLE_DOCUMENT_PATH_Q
        )
        return cls.get_corpus_documents(user, corpus, include_caml=True).filter(
            pk__in=articles.values("document_id")
        )

    @classmethod
    def readable_article(cls, user: UserOrAnonymous, corpus: Corpus) -> Document | None:
        """The article that ``corpus.readme_caml_document`` points to, for ``user``.

        For callers that have checked corpus READ, as GraphQL does before it hands
        out a corpus. That covers the article too, but not past a wall around it. The
        pointer saves the lookup by path for each corpus of a list.
        """
        article = corpus.readme_caml_document
        if article is None or ethical_walls.walled(user, article, PermissionTypes.READ):
            return None
        return article

    @classmethod
    def readable_article_versions(
        cls, user: UserOrAnonymous, corpus: Corpus, versions: list[Document]
    ) -> list[Document]:
        """Those of ``versions`` of the article that ``user`` may read, in their order.

        For callers that have checked corpus READ, like ``readable_article``. As for any
        file, that covers the current version only. The article belongs to the corpus, so
        its creator reads every version, whoever wrote it. A wall around a version stops
        all of them.
        """
        from opencontractserver.documents.models import Document

        pks = {version.pk for version in versions}
        walled = ethical_walls.walled_rows(Document, user).filter(pk__in=pks)
        shown = pks - set(walled.values_list("pk", flat=True))
        if not is_creator(user, corpus):
            own = cls.filter_visible(Document, user).filter(pk__in=shown)
            shown &= {corpus.readme_caml_document_id, *own.values_list("pk", flat=True)}
        return [version for version in versions if version.pk in shown]

    @classmethod
    def add_document_to_corpus(
        cls,
        user: User,
        document: Document,
        corpus: Corpus,
        folder: CorpusFolder | None = None,
    ) -> tuple[Document | None, str, str]:
        """
        Add an existing document to a corpus, creating a corpus-isolated copy.

        This creates a NEW document in the corpus with:
        - Its own version_tree_id (independent version tree)
        - source_document pointing to original (provenance tracking)
        - DocumentPath linking to the corpus

        Use this when you have a document (perhaps from user's library) and want
        to add it to a corpus. The original document is unchanged.

        Args:
            user: User performing the operation
            document: Source document to copy into corpus
            corpus: Target corpus
            folder: Optional folder to place document in

        Returns:
            (corpus_document, status, error_message) where:
            - corpus_document: The NEW corpus-isolated document (not the original)
            - status: 'added' or 'already_exists'

        Permissions:
            Requires corpus UPDATE permission AND document READ permission
        """
        # Check corpus write permission
        if cls.require_permission(corpus, user, PermissionTypes.UPDATE):
            return (
                None,
                "",
                "Permission denied: You do not have write access to this corpus",
            )

        # Single centralised READ check on the source document.
        if cls.require_permission(document, user, PermissionTypes.READ):
            return (
                None,
                "",
                "Permission denied: You do not have access to this document",
            )

        try:
            # Use corpus.add_document for proper corpus isolation
            # The folder is passed through and stored in DocumentPath
            corpus_doc, status, path_record = corpus.add_document(
                document=document,
                user=user,
                folder=folder,
            )

            # Set permissions on the corpus-isolated copy
            set_permissions_for_obj_to_user(
                user,
                corpus_doc,
                [PermissionTypes.CRUD],
            )

            logger.info(
                f"Added document {document.id} to corpus {corpus.id} as {corpus_doc.id} "
                f"(status={status}) by user {user.id}"
            )

            return corpus_doc, status, ""

        except Exception as e:
            logger.exception(f"Error adding document to corpus: {e}")
            return None, "", f"Error adding document to corpus: {e}"

    @classmethod
    def add_documents_to_corpus_by_id(
        cls, user: User, corpus_pk: Any, document_ids: list[int]
    ) -> ServiceResult[int]:
        """``add_documents_to_corpus`` for the corpus with this ID, in none of its folders.

        The value is the number of documents that were added.
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(
                "Corpus not found or you do not have permission to add documents to it"
            )
        added, _ids, error = cls.add_documents_to_corpus(user, document_ids, corpus)
        return ServiceResult.failure(error) if error else ServiceResult.success(added)

    @classmethod
    def add_documents_to_corpus(
        cls,
        user: User,
        document_ids: list[int],
        corpus: Corpus,
        folder: CorpusFolder | None = None,
    ) -> tuple[int, list[int], str]:
        """
        Add multiple existing documents to a corpus.

        This is a bulk operation that creates corpus-isolated copies of each document.

        Args:
            user: User performing the operation
            document_ids: List of document IDs to add
            corpus: Target corpus
            folder: Optional folder to place documents in

        Returns:
            (added_count, added_doc_ids, error_message)

        Permissions:
            Requires corpus UPDATE permission
        """
        from opencontractserver.documents.models import Document

        # Check corpus write permission
        if cls.require_permission(corpus, user, PermissionTypes.UPDATE):
            return (
                0,
                [],
                "Permission denied: You do not have write access to this corpus",
            )

        # Get accessible documents in a single query — ``visible_to_user``
        # encapsulates the creator / is_public / object-permission-READ rules that the
        # singular ``add_document_to_corpus`` runs per-doc, but in one
        # ``Q(creator=user) | Q(is_public=True) | Q(id__in=permitted_ids)``
        # filter. Closes the N+1 the previous per-doc shim loop introduced.
        documents = list(cls.filter_visible(Document, user).filter(pk__in=document_ids))
        left_out = set(document_ids) - {doc.pk for doc in documents}
        cls.went_without(user, Document, left_out)
        covered = access.covered_documents(user)
        cls.went_without(
            user, Document, left_out, PermissionTypes.CREATE, among=covered
        )

        added_count = 0
        added_ids = []
        errors = []

        for doc in documents:
            corpus_doc, status, error = cls.add_document_to_corpus(
                user=user,
                document=doc,
                corpus=corpus,
                folder=folder,
            )
            if corpus_doc:
                added_count += 1
                added_ids.append(corpus_doc.id)
            elif error:
                errors.append(f"Doc {doc.id}: {error}")

        error_msg = "; ".join(errors) if errors else ""
        return added_count, added_ids, error_msg

    @classmethod
    def remove_document_from_corpus(
        cls,
        user: User,
        document: Document,
        corpus: Corpus,
    ) -> tuple[bool, str]:
        """
        Remove a document from a corpus (soft delete).

        This creates a soft-delete DocumentPath record maintaining history.
        The document is not permanently deleted and can be restored.

        Args:
            user: User performing the operation
            document: Document to remove
            corpus: Corpus to remove from

        Returns:
            (success, error_message)

        Permissions:
            Requires corpus DELETE permission, and no wall around the document
        """
        if cls.require_permission(corpus, user, PermissionTypes.DELETE):
            return (
                False,
                "Permission denied: You do not have delete access to this corpus",
            )
        if not cls._may_file(user, document, corpus):
            return False, "Document not found in corpus"

        try:
            deleted_paths = corpus.remove_document(document=document, user=user)

            if not deleted_paths:
                return False, "Document not found in corpus"

            logger.info(
                f"Removed document {document.id} from corpus {corpus.id} "
                f"({len(deleted_paths)} paths) by user {user.id}"
            )

            return True, ""

        except Exception as e:
            logger.exception(f"Error removing document from corpus: {e}")
            return False, f"Error removing document from corpus: {e}"

    @classmethod
    def remove_documents_from_corpus_by_id(
        cls, user: User, corpus_pk: Any, document_ids: list[int]
    ) -> ServiceResult[int]:
        """``remove_documents_from_corpus`` for the corpus with this ID.

        The value is the number of documents that were removed.
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(
                "Corpus not found or you do not have permission to remove documents "
                "from it"
            )
        removed, error = cls.remove_documents_from_corpus(user, document_ids, corpus)
        return ServiceResult.failure(error) if error else ServiceResult.success(removed)

    @classmethod
    def remove_documents_from_corpus(
        cls,
        user: User,
        document_ids: list[int],
        corpus: Corpus,
    ) -> tuple[int, str]:
        """
        Remove multiple documents from a corpus (soft delete).

        Args:
            user: User performing the operation
            document_ids: List of document IDs to remove
            corpus: Corpus to remove from

        Returns:
            (removed_count, error_message). All of them are removed, or none.

        Permissions:
            Requires corpus DELETE permission. A document behind a wall is
            skipped like one that is not in the corpus.
        """
        from opencontractserver.corpuses.services.lifecycle import (
            DocumentLifecycleService,
        )
        from opencontractserver.documents.models import Document

        if cls.require_permission(corpus, user, PermissionTypes.DELETE):
            return 0, "Permission denied: You do not have delete access to this corpus"

        shown = cls.get_corpus_documents(user, corpus).filter(pk__in=document_ids)
        found = set(shown.order_by().values_list("pk", flat=True))
        cls.went_without(user, Document, set(document_ids) - found)
        try:
            removed = DocumentLifecycleService.bulk_soft_delete_documents(
                corpus, found, user
            )
        except Exception as e:
            logger.exception("Error removing documents from corpus %s", corpus.pk)
            return 0, f"Error removing documents from corpus: {e}"
        logger.info(
            "Removed %s documents from corpus %s by user %s",
            removed,
            corpus.pk,
            user.pk,
        )
        return removed, ""


also_decides(
    "documents.Document",
    "open it, by itself or in a corpus",
    "corpuses/services/corpus_documents.py::can_open",
    CorpusDocumentService.can_open,
)
