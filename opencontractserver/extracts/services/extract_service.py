"""Extract result queries requiring source, parent and document access."""

from typing import TYPE_CHECKING, Any, Optional

from django.db.models import QuerySet

from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.sources import extract_details

if TYPE_CHECKING:
    from opencontractserver.extracts.models import Extract


class ExtractService(BaseService):
    """
    Optimized queries for Extract model with hybrid permission model.

    Permission model:
    - Extract has its own permissions (can be shared independently)
    - BUT visibility requires corpus permissions too
    - Datacells within are filtered by document permissions
    """

    @classmethod
    def check_extract_permission(
        cls, user, extract_id: int, context: Optional[Any] = None
    ) -> tuple[bool, Optional["Extract"]]:
        """
        Check if user can access an extract.
        Returns (has_permission, extract_object)

        Args:
            user: The requesting user
            extract_id: The extract ID to check
            context: Optional GraphQL context (``info.context``) threaded into
                ``user_can`` so Tier-2 request-scoped permission caching applies.
        """
        try:
            row = extract_details(user).filter(pk=extract_id).first()
        except (TypeError, ValueError, OverflowError):
            return False, None
        return row is not None, row

    @classmethod
    def get_visible_extracts(
        cls,
        user,
        corpus_id: Optional[int] = None,
        context: Optional[Any] = None,
    ) -> QuerySet:
        """
        Get extracts visible to user based on:
        1. User has permission on extract object
        2. User has READ permission on corpus

        Args:
            user: The requesting user
            corpus_id: Optional corpus ID to scope the query
            context: Optional GraphQL context (``info.context``) threaded into
                ``user_can`` so Tier-2 request-scoped permission caching applies.
        """
        qs = extract_details(user, corpus_id)
        qs = (
            qs.select_related("fieldset", "corpus", "creator", "corpus_action")
            .prefetch_related("documents", "fieldset__columns")
            .distinct()
        )

        return qs

    @classmethod
    def get_extract_datacells(
        cls, extract: "Extract", user, document_id: Optional[int] = None
    ) -> QuerySet:
        """
        Get datacells from an extract, filtered by document permissions.
        """
        from opencontractserver.documents.models import Document
        from opencontractserver.extracts.models import Datacell

        documents = cls.filter_visible(Document, user, lightweight=True)
        if document_id is not None:
            documents = documents.filter(pk=document_id)
        else:
            documents = documents.filter(pk__in=extract.documents.values("pk"))
        qs = Datacell.objects.filter(
            extract__in=extract_details(user).filter(pk=extract.pk),
            document__in=documents,
        )

        # Optimize query
        qs = (
            qs.select_related(
                "column", "column__fieldset", "document", "approved_by", "rejected_by"
            )
            .prefetch_related("sources")
            .distinct()
        )

        return qs

    @classmethod
    def get_visible_documents(cls, extract: "Extract", user) -> QuerySet:
        """Return the extract's documents the ``user`` can READ.

        Effective permission is ``MIN(document, corpus)`` per CLAUDE.md, so a
        single bulk ``visible_to_user`` filter replaces a per-document
        permission loop (no N+1). Mirrors the document-filtering used by
        :meth:`get_extract_datacells`.

        scoped admin access (2026-05): superusers are computed like a normal
        user — ``visible_to_user`` carries no all-documents bypass.
        """
        from opencontractserver.documents.models import Document

        return Document.objects.visible_to_user(user).filter(
            id__in=extract.documents.values("id")
        )

    @classmethod
    def filter_documents_in_scope(
        cls, user, corpus, documents: QuerySet, *, request: Any = None
    ) -> QuerySet:
        """Narrow ``documents`` to those a cell run over ``corpus`` accepts.

        Use it wherever documents are added to an extract, so no row is stored
        that ``cell_document.authorized_corpus`` will refuse at run time. Bulk
        adds of a whole corpus may call
        ``CorpusDocumentService.get_corpus_documents_visible_to_user`` directly:
        it is the same rule. Extraction returns and persists document text, so
        a corpus extract uses the ``MIN(document, corpus)`` semantic
        (:meth:`CorpusDocumentService.get_corpus_documents_visible_to_user`),
        like authority enrichment. That service requires a *live* path, a
        subset of the surviving paths the worker accepts, so every row admitted
        here passes the worker unless access or membership changes later. A
        corpus-less extract runs any document the user can read.
        """
        from opencontractserver.corpuses.services import CorpusDocumentService
        from opencontractserver.documents.models import Document

        if corpus is None:
            allowed = Document.objects.visible_to_user(user)
        else:
            allowed = CorpusDocumentService.get_corpus_documents_visible_to_user(
                user, corpus, include_caml=True, request=request
            )
        return documents.filter(pk__in=allowed.values("pk"))
