"""Extract read-service — visibility and permission queries for ``Extract``.

Relocated from the former ``annotations/query_optimizer.py`` (where the
``ExtractQueryOptimizer`` class was misfiled — ``Extract`` is an
``extracts`` concern, not an ``annotations`` one) into its correct app as
Phase 3 of the service-layer centralization roadmap — see
``docs/refactor_plans/2026-05-19-service-layer-centralization-design.md``.

Behaviour is preserved exactly — this is a relocation, not a rewrite.
"""

from typing import TYPE_CHECKING, Any, Optional

from django.db.models import Exists, OuterRef, Q, QuerySet

from opencontractserver.shared.services import BaseService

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
        from opencontractserver.extracts.models import Extract
        from opencontractserver.types.enums import PermissionTypes

        # scoped admin access, 2026-05: admins computed like a normal user
        # Extracts are NEVER visible to anonymous users (2026-06
        # permissioning audit) — deny before any lookup so the response is
        # indistinguishable from "not found" (IDOR posture).
        if getattr(user, "is_anonymous", True):
            return False, None

        try:
            # Deliberately bypasses ``visible_to_user`` so the service can
            # distinguish extract-level and corpus-level denial below. The
            # anonymous guard above is load-bearing for this unfenced lookup.
            extract = Extract.objects.get(id=extract_id)

            # Check extract-level permission
            has_extract_perm = extract.creator_id == user.id or extract.user_can(
                user, PermissionTypes.READ, request=context
            )

            if not has_extract_perm:
                return False, None

            # Check corpus permission if extract has a corpus
            if extract.corpus:
                has_corpus_perm = (
                    extract.corpus.is_public
                    or extract.corpus.creator_id == user.id
                    or extract.corpus.user_can(
                        user, PermissionTypes.READ, request=context
                    )
                )
                if not has_corpus_perm:
                    return False, None

            return True, extract

        except (TypeError, ValueError, Extract.DoesNotExist):
            return False, None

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
        from opencontractserver.corpuses.models import (
            Corpus,
            CorpusUserObjectPermission,
        )
        from opencontractserver.extracts.models import Extract
        from opencontractserver.types.enums import PermissionTypes

        # scoped admin access, 2026-05: admins computed like a normal user
        if user is None or getattr(user, "is_anonymous", True):
            # Extracts are NEVER visible to anonymous users (2026-06
            # permissioning audit) — matches ExtractManager and the
            # annotation/relationship privacy gates. The previous
            # public-extract branch here was drift copied from the
            # analysis service. (Same fail-closed guard shape as
            # check_extract_permission and the manager.) Early return —
            # the corpus-scope and prefetch logic below is
            # authenticated-only.
            return Extract.objects.none()

        # Import permission models
        from opencontractserver.corpuses.models import (
            CorpusGroupObjectPermission,
        )
        from opencontractserver.extracts.models import (
            ExtractGroupObjectPermission,
            ExtractUserObjectPermission,
        )

        user_group_ids = user.groups.values_list("id", flat=True)

        # Get extracts where:
        # 1. User has READ permission on the extract (creator, public, or a
        #    user-/group-level guardian READ grant) AND
        # 2. User has READ permission on the corpus (same shapes).
        # Both legs honour GROUP grants and match exact read_* codenames —
        # the previous user-table-only Exists (and the corpus leg's
        # ``codename__contains="read"`` substring match) drifted from
        # ``check_extract_permission``'s ``user_can`` checks, which resolve
        # group grants and the exact read codename (2026-06 audit
        # follow-up; same filter/check parity class as the privacy gates).
        qs = Extract.objects.filter(
            # User must have extract READ (creator, public, or guardian)
            Q(creator=user)
            | Q(is_public=True)
            | Exists(
                ExtractUserObjectPermission.objects.filter(
                    user=user,
                    content_object_id=OuterRef("id"),
                    permission__codename="read_extract",
                )
            )
            | Exists(
                ExtractGroupObjectPermission.objects.filter(
                    group_id__in=user_group_ids,
                    content_object_id=OuterRef("id"),
                    permission__codename="read_extract",
                )
            )
        ).filter(
            # AND user must have corpus permission
            Q(corpus__isnull=True)  # No corpus needed
            | Q(corpus__creator=user)
            | Q(corpus__is_public=True)
            | Exists(
                CorpusUserObjectPermission.objects.filter(
                    user=user,
                    content_object_id=OuterRef("corpus_id"),
                    permission__codename="read_corpus",
                )
            )
            | Exists(
                CorpusGroupObjectPermission.objects.filter(
                    group_id__in=user_group_ids,
                    content_object_id=OuterRef("corpus_id"),
                    permission__codename="read_corpus",
                )
            )
        )

        # Filter by corpus if specified
        if corpus_id:
            # Check corpus permission. Anonymous callers already returned
            # above — only authenticated users reach this check.
            try:
                corpus = Corpus.objects.get(id=corpus_id)
                # scoped admin access, 2026-05: admins computed like a normal user
                if not corpus.user_can(user, PermissionTypes.READ, request=context):
                    return Extract.objects.none()
            except Corpus.DoesNotExist:
                return Extract.objects.none()

            qs = qs.filter(corpus_id=corpus_id)

        # Optimize query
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
        from opencontractserver.types.enums import PermissionTypes

        # Start with all datacells in the extract
        qs = Datacell.objects.filter(extract=extract)

        if document_id:
            # Filter to specific document if requested
            qs = qs.filter(document_id=document_id)

            # Check document permission
            # scoped admin access, 2026-05: admins computed like a normal user
            try:
                doc = Document.objects.get(id=document_id)
                if not doc.user_can(user, PermissionTypes.READ):
                    return Datacell.objects.none()
            except Document.DoesNotExist:
                return Datacell.objects.none()
        else:
            # Filter to only documents user can read
            # scoped admin access, 2026-05: admins computed like a normal user
            readable_doc_ids = list(
                Document.objects.visible_to_user(user)
                .filter(id__in=extract.documents.values("id"))
                .values_list("id", flat=True)
            )

            if not readable_doc_ids:
                return Datacell.objects.none()

            qs = qs.filter(document_id__in=readable_doc_ids)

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
