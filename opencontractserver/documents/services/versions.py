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

from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Exists, OuterRef

from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.shared.services.authorization.ethical_walls import walled
from opencontractserver.shared.services.authorization.other_rules import also_decides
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

    @classmethod
    def can_replace_document(cls, user, path, *, attempt=True, whoever_wrote_it=False):
        """Put a new version at ``path``: by upload, or by restoring an earlier one.

        UPDATE on the corpus is asked separately. The document at the path must be the user's
        to change as well, or theirs from the first version: a version from an earlier release
        belongs to its uploader.
        ``whoever_wrote_it`` leaves that out, for a caller with a rule of its own.
        An ethical wall stops all of them.
        """
        document, update = path.document, PermissionTypes.UPDATE
        if (
            user.is_authenticated
            and (whoever_wrote_it or cls.tree_owner_id(document) == user.pk)
            and not walled(user, document, update)
        ):
            return True
        if attempt:
            return not cls.require_permission(document, user, update)
        return cls.user_has(document, user, update)

    @staticmethod
    def tree_owner_id(document):
        """The creator of the first version, whom new versions of it belong to."""
        from opencontractserver.documents.models import Document

        return (
            Document.objects.filter(version_tree_id=document.version_tree_id)
            .order_by("pk")
            .values_list("creator_id", flat=True)
            .first()
        )

    @classmethod
    def get_version_counts_by_tree(
        cls,
        user,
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

        Returns:
            A plain ``dict`` keyed by ``version_tree_id`` (UUID) with visible
            document counts as values. Trees with no visible documents are
            absent from the dict; resolvers should fall back to a sensible
            default (typically 1, since the resolver is only called on a
            document the user can already see).
        """
        from opencontractserver.documents.models import Document

        memo = request_memo("readable versions by document")
        key = getattr(user, "pk", None)
        if key not in memo:
            rows = (
                cls.filter_visible(Document, user)
                .values("version_tree_id")
                .annotate(c=Count("id"))
            )
            memo[key] = {r["version_tree_id"]: r["c"] for r in rows}
        return memo[key]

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
            .filter(
                document__in=introduced_by, corpus__in=cls.filter_visible(Corpus, user)
            )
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
    def can_restore(cls, user, document, corpus_id) -> bool:
        """Whether ``user`` may put an earlier version of ``document`` back.

        Restoring replaces the document that is current in the corpus, so that
        is the document that counts, whichever version is being looked at.
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_id, user)
        if corpus is None or not cls.user_has(corpus, user, PermissionTypes.UPDATE):
            return False
        path = cls._current_path(corpus, document)
        return path is not None and cls.can_replace_document(user, path, attempt=False)

    @classmethod
    def restore_to_version(cls, user, version_id, corpus_id) -> ServiceResult:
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
        version = cls.get_or_none(
            Document, version_id, user, wanted_for=PermissionTypes.UPDATE
        )
        corpus = cls.get_or_none(Corpus, corpus_id, user, PermissionTypes.UPDATE)
        if version is None or corpus is None:
            return denied

        with transaction.atomic():
            path = cls._current_path(corpus, version, lock=True)
            if path is None:
                return ServiceResult.failure("Document not found in this corpus")
            if not cls.can_replace_document(user, path):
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


def _restores(user, document) -> bool:
    """In one of the corpuses that have some version of it."""
    from opencontractserver.documents.models import DocumentPath

    if not DocumentVersionService.user_has(document, user, PermissionTypes.READ):
        return False
    paths = DocumentPath.objects.live(
        document__version_tree_id=document.version_tree_id
    )
    corpuses = paths.values_list("corpus_id")
    return any(
        DocumentVersionService.can_restore(user, document, corpus_id)
        for (corpus_id,) in corpuses
    )


also_decides(
    "documents.Document",
    "put an earlier version back",
    "documents/services/versions.py::can_restore",
    _restores,
)


def _replaces(user, document) -> bool:
    """In one of its corpuses. That takes UPDATE there as well."""
    from opencontractserver.documents.models import DocumentPath

    paths = DocumentPath.objects.live(document=document).select_related("corpus")
    return any(
        DocumentVersionService.user_has(path.corpus, user, PermissionTypes.UPDATE)
        and DocumentVersionService.can_replace_document(user, path, attempt=False)
        for path in paths
    )


also_decides(
    "documents.Document",
    "replace it",
    "documents/services/versions.py::can_replace_document",
    _replaces,
)
