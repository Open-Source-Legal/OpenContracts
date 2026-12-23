"""Document version service — version-tree metadata and restoring a version.

Documents in the same ``version_tree_id`` represent successive content
versions of the same logical document (Rule C1). The
``DocumentType.versionCount`` GraphQL field surfaces the size of that
tree to the UI, so any list view that selects it would otherwise issue
one ``COUNT(*)`` per row — the classic N+1 storm.

``DocumentVersionService`` batches that work into a single aggregated
query per request, scoped to documents the user is allowed to read so
the badge cannot be used to enumerate hidden versions.

Migrated from ``documents/query_optimizer.py`` as Phase 4 of the
service-layer centralization roadmap — see
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

from typing import Any, Optional
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Exists, OuterRef

from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.corpuses import (
    active_paths,
    can_replace_document,
)
from opencontractserver.shared.services.authorization.standard import readable_rows
from opencontractserver.types.enums import PermissionTypes

# What a restored version takes from the version it restores.
RESTORED_FIELDS = (
    "title",
    "description",
    "custom_meta",
    "pdf_file",
    "txt_extract_file",
    "pawls_parse_file",
    "icon",
    "page_count",
    "file_type",
    "pdf_file_hash",
)


class DocumentVersionService(BaseService):
    """Permission-aware access to the versions of a document."""

    _VERSION_COUNTS_CACHE_KEY = "_doc_version_counts_by_tree"

    @classmethod
    def get_version_counts_by_tree(
        cls,
        user,
        *,
        request: Optional[Any] = None,
    ) -> dict[UUID, int]:
        """
        Return a mapping ``{version_tree_id: count}`` of visible documents per
        version tree, computed in a single aggregated SQL query.

        Replaces the per-document ``.count()`` pattern in
        ``resolve_version_count`` (config/graphql/document_types.py), which
        produced N+1 query storms when ``versionCount`` was selected on a
        paginated documents connection.

        The aggregation is scoped to ``Document.objects.visible_to_user(user)``
        so the badge cannot leak the existence of versions the user is not
        allowed to see.

        Args:
            user: The requesting user.
            request: Optional request object for request-level caching. When
                provided, the result is cached on the request keyed by user
                so repeated resolvers in the same request share the work.

        Returns:
            A plain ``dict`` keyed by ``version_tree_id`` (UUID) with visible
            document counts as values. Trees with no visible documents are
            absent from the dict; resolvers should fall back to a sensible
            default (typically 1, since the resolver is only called on a
            document the user can already see).
        """
        from opencontractserver.documents.models import Document

        cache_obj_key = f"{cls._VERSION_COUNTS_CACHE_KEY}_{getattr(user, 'id', None)}"
        if request is not None and hasattr(request, cache_obj_key):
            return getattr(request, cache_obj_key)

        rows = (
            Document.objects.visible_to_user(user)
            .values("version_tree_id")
            .annotate(c=Count("id"))
        )
        result: dict[UUID, int] = {r["version_tree_id"]: r["c"] for r in rows}

        if request is not None:
            setattr(request, cache_obj_key, result)
        return result

    @staticmethod
    def introducing_paths():
        """The first path of each document. Its creator is who added that version."""
        from opencontractserver.documents.models import DocumentPath

        earlier = DocumentPath.objects.filter(
            document_id=OuterRef("document_id"), pk__lt=OuterRef("pk")
        )
        return DocumentPath.objects.filter(~Exists(earlier))

    @classmethod
    def get_contributor(cls, document):
        """Who added this version, for the system rather than for a viewer."""
        path = (
            cls.introducing_paths()
            .filter(document_id=document.id)
            .select_related("creator")
            .first()
        )
        return path.creator if path else document.creator

    @classmethod
    def get_contributors(cls, user, documents) -> dict[int, Any]:
        """Who put each version in place, as the corpora ``user`` can read tell it.

        Returns:
            ``{document_id: user}`` with a fallback on the document's creator.
        """
        from opencontractserver.corpuses.models import Corpus

        introduced_by = {document.pk: document.creator for document in documents}
        paths = (
            cls.introducing_paths()
            .filter(document__in=introduced_by, corpus__in=readable_rows(Corpus, user))
            .select_related("creator")
        )
        introduced_by.update((path.document_id, path.creator) for path in paths)
        return introduced_by

    @staticmethod
    def _current_path(corpus, document, *, lock=False):
        """The live path in ``corpus`` of the tree that ``document`` belongs to."""
        paths = active_paths(corpus.pk).filter(
            document__version_tree_id=document.version_tree_id
        )
        if lock:
            paths = paths.select_for_update(of=("self",))
        return paths.select_related("document", "corpus", "folder").first()

    @classmethod
    def can_restore(cls, user, document, corpus_id, *, request=None) -> bool:
        """Whether ``user`` may put an earlier version of ``document`` back.

        Restoring replaces the document that is current in the corpus, so that
        is the document that counts, whichever version is being looked at.
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(
            Corpus, corpus_id, user, PermissionTypes.UPDATE, request=request
        )
        path = corpus and cls._current_path(corpus, document)
        return bool(path and can_replace_document(user, path, request=request))

    @classmethod
    def restore_to_version(
        cls, user, version_id, corpus_id, *, request=None
    ) -> ServiceResult:
        """Make the content of an earlier version current again, as a new version.

        Takes READ on the version being restored and the rights an upload over
        the current document takes: UPDATE on the corpus and on that document.

        Returns:
            The new ``DocumentPath``; its ``document`` is the new version.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import Document
        from opencontractserver.documents.versioning import add_version

        denied = ServiceResult.failure(
            "Document or corpus not found, or you do not have permission to access "
            "them"
        )
        version = cls.get_or_none(Document, version_id, user, request=request)
        corpus = cls.get_or_none(
            Corpus, corpus_id, user, PermissionTypes.UPDATE, request=request
        )
        if version is None or corpus is None:
            return denied

        with transaction.atomic():
            path = cls._current_path(corpus, version, lock=True)
            if path is None:
                return ServiceResult.failure("Document not found in this corpus")
            if not can_replace_document(user, path, request=request):
                return denied
            if not path.document.is_current:
                return ServiceResult.failure(
                    "Cannot find current version of this document"
                )
            if path.document_id == version.pk:
                return ServiceResult.failure("Cannot restore to current version")
            _document, new_path = add_version(
                path, user, **{name: getattr(version, name) for name in RESTORED_FIELDS}
            )
        cls.log_action(f"Restored document version {version.pk} in", corpus, user)
        return ServiceResult.success(new_path)
