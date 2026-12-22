"""Corpus-row CRUD for the corpus service layer.

``CorpusService`` owns operations on the :class:`Corpus` row itself —
deletion, visibility changes, markdown-description versioning, the
create-time creator-permission grant, and the update-time embedder guard. It
also owns the lookup of a corpus by its slugs (``get_visible_by_slug``).
This closes the design-doc §3 Problem 3 gap: corpus *contents* had a service
(:mod:`opencontractserver.corpuses.services.corpus_documents` and siblings)
but the corpus *row* had none, so its business logic lived inline in
``config/graphql/corpus_mutations.py``.

The generic create/update mechanics (DRF serializer validation + save) stay
in the shared ``DRFMutation`` infrastructure; only the corpus-specific logic
is centralised here.

Part of issue #1716, service-layer centralization Phase 2B — see
``docs/refactor_plans/2026-05-22-service-layer-phase2bc-corpus-service-and-caller-migration.md``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.core.exceptions import MultipleObjectsReturned, ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError

from opencontractserver.constants.discovery import MAX_AMBIGUOUS_CORPUSES_LISTED
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.shared.slug_utils import (
    format_corpus_address,
    parse_corpus_address,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document
    from opencontractserver.users.models import User
    from opencontractserver.users.types import UserOrAnonymous

logger = logging.getLogger(__name__)


class AmbiguousCorpusSlug(MultipleObjectsReturned):
    """A slug given without a creator matches several corpuses the caller can read.

    The message names only those corpuses. It never hints at a corpus that has
    the same slug and that the caller cannot read.
    """

    def __init__(self, corpus_slug: str, creator_slugs: list[str | None]) -> None:
        listed = [
            format_corpus_address(corpus_slug, creator_slug)
            for creator_slug in creator_slugs[:MAX_AMBIGUOUS_CORPUSES_LISTED]
        ]
        if len(creator_slugs) > MAX_AMBIGUOUS_CORPUSES_LISTED:
            listed.append("and others")
        super().__init__(
            f"More than one corpus you can access has the slug '{corpus_slug}'. "
            f"Name its creator too, as creator_slug/corpus_slug: {', '.join(listed)}"
        )


class CorpusService(BaseService):
    """Corpus-row CRUD and corpus-level permission operations.

    Read access to corpora stays on the Tier-0 manager
    (``Corpus.objects.visible_to_user`` / ``get_for_user_or_none``); this
    service owns the *write* surface of the corpus row, and the one lookup by
    slug, because a corpus slug alone does not identify a corpus.
    """

    @classmethod
    def get_visible_by_slug(
        cls,
        user: UserOrAnonymous,
        corpus_slug: str,
        creator_slug: str | None = None,
    ) -> Corpus:
        """The one corpus with these slugs that ``user`` can read.

        Corpus slugs are unique per creator, so ``corpus_slug`` with
        ``creator_slug`` names at most one corpus. Without ``creator_slug`` (or
        with an empty one) the slug must match a single corpus among those
        ``user`` can read.

        Raises:
            Corpus.DoesNotExist: No readable corpus matches. The same error
                whether the corpus or its creator is missing or the corpus is
                private.
            AmbiguousCorpusSlug: ``creator_slug`` was left out and several
                readable corpuses match.
        """
        from opencontractserver.corpuses.models import Corpus

        matches = cls.filter_visible(Corpus, user).filter(slug=corpus_slug)
        if creator_slug:
            matches = matches.filter(creator__slug=creator_slug)
        # One more than an error lists, to tell whether there are others.
        found = list(
            matches.order_by("creator__slug")[: MAX_AMBIGUOUS_CORPUSES_LISTED + 1]
        )
        if not found:
            raise Corpus.DoesNotExist("Corpus matching query does not exist.")
        if len(found) > 1:
            raise AmbiguousCorpusSlug(corpus_slug, [c.creator.slug for c in found])
        return found[0]

    @classmethod
    def get_visible_by_address(
        cls, user: UserOrAnonymous, corpus_address: str
    ) -> Corpus:
        """``get_visible_by_slug`` for a ``{creator_slug}/{corpus_slug}`` address."""
        return cls.get_visible_by_slug(user, *parse_corpus_address(corpus_address))

    @classmethod
    def update_description(
        cls,
        user: User,
        corpus: Corpus,
        new_content: str,
    ) -> ServiceResult[Document | None]:
        """Update a corpus's markdown description by writing a Readme.CAML doc.

        Routes through
        :func:`opencontractserver.documents.versioning.import_document` —
        the canonical dual-tree workhorse — so the editor write path uses
        the same versioning mechanics as every other CAML write (V2 import
        shim, migration backfill, agent edit tool). First call creates the
        Readme.CAML Document and its root ``DocumentPath``; subsequent
        calls create new version-tree siblings, atomically flipping the
        old Document's and DocumentPath's ``is_current`` flags. The
        Document ``post_save`` signal cascades the cache refresh onto
        ``Corpus.description`` / ``.description_preview`` /
        ``.readme_caml_document_id``.

        Creator-only by design: even collaborators with a guardian UPDATE
        grant cannot edit the description, so revision history stays
        attributable to a single author. Callers MUST have already gated
        corpus READ (the GraphQL wrapper does so via ``get_for_user_or_none``).

        Returns ``ServiceResult.success`` whose value is the new Readme.CAML
        :class:`Document` head, or ``None`` when ``new_content`` is
        byte-identical to the current Readme.CAML body (no new version
        created).

        Spec:
            ``docs/superpowers/specs/2026-05-27-canonical-caml-description-refactor-design.md``
            §4.6.
        """
        from opencontractserver.constants.document_processing import (
            CAML_ARTICLE_TITLE,
            MARKDOWN_MIME_TYPE,
        )
        from opencontractserver.corpuses.services.corpus_documents import (
            CorpusDocumentService,
        )
        from opencontractserver.corpuses.services.description_cache import (
            read_caml_body,
        )
        from opencontractserver.documents.versioning import import_document

        if corpus.creator_id != getattr(user, "id", None):
            return ServiceResult.failure(
                "Corpus not found or you do not have permission to update it."
            )

        # No-op when the candidate body is byte-identical to the current
        # CAML head. ``import_document`` does not deduplicate on content
        # (see its docstring: "No content-based deduplication is
        # performed"), so we filter the no-op here to match the
        # pre-refactor contract (``update_description`` returned ``None``
        # for unchanged content).
        candidate_body = new_content or ""
        existing = CorpusDocumentService.get_corpus_caml_articles(user, corpus).first()
        if existing is not None:
            current_body = read_caml_body(existing)
            if current_body == candidate_body:
                return ServiceResult.success(None)
        elif candidate_body == "":
            # No CAML doc yet and the new body is empty — nothing to do.
            return ServiceResult.success(None)

        doc, _status, _path = import_document(
            corpus=corpus,
            path=CAML_ARTICLE_TITLE,
            content=candidate_body.encode("utf-8"),
            user=user,
            file_type=MARKDOWN_MIME_TYPE,
            title=CAML_ARTICLE_TITLE,
        )
        cls.log_action("Updated description for", corpus, user)
        return ServiceResult.success(doc)

    @classmethod
    def ensure_readme_caml_default(
        cls,
        user: User,
        corpus: Corpus,
    ) -> ServiceResult[Document | None]:
        """Ensure the corpus has a structural ``Readme.CAML`` (idempotent).

        The deterministic, non-LLM default path. A corpus's article should
        compose the live corpus-intelligence overview by default, but until now
        the only thing that wrote a ``Readme.CAML`` was the LLM auto-branding
        agent — a corpus created with branding disabled (or opted out) had no
        article at all. This method closes that gap:

        * **No article yet** → write the deterministic structural default
          (title + optional description + intelligence block) via
          :meth:`update_description`.
        * **Article exists** → append the intelligence block only if absent
          (via ``ensure_intelligence_block`` below). When the article already
          embeds the overview, the result is byte-identical to the current
          body, so :meth:`update_description` dedupes it to a ``None`` no-op
          (no new version is written).

        Creator-gated through :meth:`update_description`; safe to call on every
        corpus creation and from the idempotent backfill command.
        """
        from opencontractserver.corpuses.caml_intelligence import (
            build_default_readme_caml,
            ensure_intelligence_block,
        )
        from opencontractserver.corpuses.services.corpus_documents import (
            CorpusDocumentService,
        )
        from opencontractserver.corpuses.services.description_cache import (
            read_caml_body,
        )

        articles = CorpusDocumentService.get_corpus_caml_articles(user, corpus)
        existing = articles.first()
        if existing is None:
            new_content = build_default_readme_caml(corpus.title, corpus.description)
        else:
            # Known limitation: a corpus may carry more than one ``Readme.CAML``
            # (e.g. a fork that imported one alongside a generated one). We
            # deterministically target ``.first()``; log when there's ambiguity
            # so multi-README corpora are visible in backfill output for the
            # follow-up dedup work rather than being silently single-targeted.
            extra = articles.count() - 1
            if extra > 0:
                logger.warning(
                    "Corpus %s has %d Readme.CAML articles; targeting the first "
                    "(id=%s) and leaving %d untouched.",
                    corpus.id,
                    extra + 1,
                    existing.id,
                    extra,
                )
            # Preserve the author's article; append the block only when it is
            # missing. ``ensure_intelligence_block`` is idempotent, so an
            # article that already embeds the overview yields byte-identical
            # content and ``update_description`` returns a ``None`` no-op.
            new_content = ensure_intelligence_block(read_caml_body(existing))

        return cls.update_description(user, corpus, new_content)

    @classmethod
    def update_icon(
        cls,
        user: User,
        corpus: Corpus,
        *,
        image_bytes: bytes,
        extension: str,
    ) -> ServiceResult[None]:
        """Persist a logo image to ``corpus.icon`` (creator-only).

        Mirrors :meth:`update_description`'s creator-only contract so an
        auto-generated (or agent-generated) logo carries the same write
        authority as the rest of the corpus row — even a collaborator with a
        guardian UPDATE grant cannot replace the icon. Callers MUST have
        already gated corpus READ.

        The bytes are written through the configured storage backend
        (LOCAL / S3 / GCP) via ``ContentFile``; ``FieldFile.save`` persists the
        corpus row so the new ``icon`` path is durable. Returns an empty
        success result, or a permission failure.
        """
        if corpus.creator_id != getattr(user, "id", None):
            return ServiceResult.failure(
                "Corpus not found or you do not have permission to update it."
            )

        import uuid

        from django.core.files.base import ContentFile

        ext = (extension or "png").lstrip(".")
        # Short UUID segment so a Celery retry writes a distinct object rather
        # than overwriting (S3) or accumulating storage-suffixed orphans (local).
        filename = f"corpus_logo_{corpus.pk}_{uuid.uuid4().hex[:8]}.{ext}"
        corpus.icon.save(filename, ContentFile(image_bytes), save=True)
        cls.log_action("Updated icon for", corpus, user)
        return ServiceResult.success(None)

    @classmethod
    def delete_corpus(
        cls,
        user: User,
        corpus: Corpus,
        *,
        request: Any = None,
    ) -> ServiceResult[None]:
        """Delete a corpus after the personal / lock / permission checks.

        Callers MUST have already gated corpus READ. The checks run in the
        same order as the former inline mutation logic: personal-corpus
        guard, then the user-lock guard, then the DELETE permission gate.

        The corpus's documents stay, as standalone documents. Its shared
        memory is not one of them and is deleted with it.
        """
        from opencontractserver.documents.models import Document

        if corpus.is_personal:
            return ServiceResult.failure(
                "Cannot delete your personal 'My Documents' corpus. "
                "This corpus is automatically managed and stores your "
                "uploaded documents."
            )

        # User-lock check: the lock holder (or a superuser, via the
        # ``require_permission`` gate below) may proceed even on a
        # backend-held lock so users can abandon stalled corpora.
        if corpus.user_lock is not None and getattr(user, "id", None) != (
            corpus.user_lock_id
        ):
            return ServiceResult.failure(
                "Specified object is locked by another user. Cannot be deleted."
            )

        error = cls.require_permission(
            corpus,
            user,
            PermissionTypes.DELETE,
            request=request,
            error_message=(
                "Corpus not found or you don't have permission to delete it."
            ),
        )
        if error:
            return ServiceResult.failure(error)

        cls.log_action("Deleting", corpus, user)
        memory_id = corpus.memory_document_id
        try:
            with transaction.atomic():
                corpus.delete()
                # Deleting a document deletes later versions of it. A memory
                # has one only if someone once uploaded a file over it, and
                # that file is theirs to keep.
                Document.objects.filter(pk=memory_id, children=None).delete()
        except ProtectedError:
            return ServiceResult.failure(
                "Corpus cannot be deleted while retained records reference it."
            )
        return ServiceResult.success(None)

    @classmethod
    def set_visibility(
        cls,
        user: User,
        corpus: Corpus,
        is_public: bool,
        *,
        request: Any = None,
    ) -> ServiceResult[str]:
        """Change a corpus's public/private visibility.

        Requires PERMISSION on the corpus (changing visibility escalates
        access, so it is gated more strictly than UPDATE). Callers MUST have
        already gated corpus READ. The success value is the user-facing
        status message.
        """
        error = cls.require_permission(
            corpus,
            user,
            PermissionTypes.PERMISSION,
            request=request,
            error_message="Corpus not found or you don't have permission",
        )
        if error:
            return ServiceResult.failure(error)

        if corpus.is_public == is_public:
            status = "public" if is_public else "private"
            return ServiceResult.success(f"Corpus is already {status}")

        if is_public:
            from opencontractserver.shared.services.authorization.corpuses import (
                check_publication,
            )

            try:
                check_publication(corpus)
            except ValidationError as conflict:
                return ServiceResult.failure(str(conflict.message))

            # Cascade public visibility to all child objects (documents,
            # annotations, analyses, ...) via the existing async task.
            # Imported locally to avoid a circular import: the tasks module
            # imports from the corpuses package at module load time.
            from opencontractserver.tasks.permissioning_tasks import (
                make_corpus_public_task,
            )

            # Defer dispatch to commit: under ``ATOMIC_REQUESTS`` an
            # unwrapped ``apply_async`` would race the worker against
            # uncommitted state (and fire against rolled-back state on
            # error). Capture ``corpus.pk`` in a local so the closure
            # doesn't depend on ``corpus`` still being attached at commit.
            corpus_pk = corpus.pk
            transaction.on_commit(
                lambda: make_corpus_public_task.si(corpus_id=corpus_pk).apply_async()
            )
            cls.log_action("Made public", corpus, user)
            return ServiceResult.success(
                "Making corpus public. This may take a moment for large corpuses."
            )

        # Make private — only the corpus flag changes. Child objects stay
        # public if they were made public, to avoid breaking existing links.
        corpus.is_public = False
        corpus.save(update_fields=["is_public"])
        cls.log_action("Made private", corpus, user)
        return ServiceResult.success("Corpus is now private")

    @classmethod
    def assert_embedder_change_allowed(
        cls,
        corpus: Corpus,
        new_embedder: str,
    ) -> str:
        """Return ``""`` when changing ``preferred_embedder`` is allowed.

        Issue #437: the preferred embedder cannot change once documents exist,
        as that would create inconsistent embeddings within the corpus — the
        ``reEmbedCorpus`` mutation is the controlled migration path. Returns a
        human-readable error string when the change is disallowed.

        Deliberately returns a plain ``str`` rather than ``ServiceResult``:
        this is a pre-save guard whose only output is an optional error
        message, so the ``ServiceResult`` success/value channel would be
        dead weight. Do not "normalise" it to ``ServiceResult``.
        """
        if new_embedder != corpus.preferred_embedder and corpus.has_documents():
            return (
                "Cannot change preferred_embedder after documents "
                "have been added to this corpus. Changing the "
                "embedder would create inconsistent embeddings. "
                "Use the reEmbedCorpus mutation to migrate to a "
                "different embedder."
            )
        return ""

    @classmethod
    def annotations_in_corpus(cls, corpus: Corpus) -> Any:
        """Every annotation reachable from ``corpus``'s current documents.

        Covers both corpus-scoped annotations and the structural annotations
        that reach their document through a shared ``StructuralAnnotationSet``
        — authority corpora use the latter almost exclusively, so a query that
        only followed ``document_id`` would see nearly nothing.
        """
        from django.db.models import Q

        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import DocumentPath

        document_ids = DocumentPath.objects.filter(
            corpus=corpus, is_current=True, is_deleted=False
        ).values_list("document_id", flat=True)
        return Annotation.objects.filter(
            Q(document_id__in=document_ids)
            | Q(structural=True, structural_set__documents__in=document_ids)
        ).distinct()

    @classmethod
    def annotation_embedding_status(
        cls,
        corpus: Corpus,
        embedder_path: str,
        *,
        dimension=None,
        configuration=None,
        annotations=None,
    ) -> Any:
        """Eligible annotations with a flag for a usable target vector.

        Readiness supplies a document's annotations and resolved identity.
        Corpus migration also considers images the target can embed.
        """
        from django.db.models import Q, Value

        from opencontractserver.constants.search import DIM_TO_FIELD_MAP
        from opencontractserver.utils.embedding_identity import (
            embeddable_annotations,
            embedding_target,
            valid_embeddings,
        )

        include_images = False
        if dimension is None:
            configuration, dimension, include_images = embedding_target(embedder_path)
        eligible = embeddable_annotations(
            cls.annotations_in_corpus(corpus) if annotations is None else annotations,
            include_images=include_images,
        )
        if not configuration or dimension not in DIM_TO_FIELD_MAP:
            return eligible.alias(has_embedding=Value(False))

        # Scope vector_norm to these annotations, not the whole installation.
        embedded = (
            valid_embeddings(embedder_path, dimension, configuration)
            .filter(annotation_id__in=eligible.values("pk"))
            .values("annotation_id")
        )
        return eligible.alias(has_embedding=Q(pk__in=embedded))

    @classmethod
    def count_annotations_missing_embeddings(
        cls, corpus: Corpus, embedder_path: str, **kwargs
    ) -> int:
        """Count the same missing vectors that re-embedding will queue."""
        eligible = cls.annotation_embedding_status(corpus, embedder_path, **kwargs)
        return eligible.filter(has_embedding=False).values("pk").count()

    @classmethod
    def grant_creator_permissions(
        cls,
        user: User,
        corpus: Corpus,
        *,
        request: Any = None,
    ) -> None:
        """Grant the creator full management rights over a new corpus.

        CRUD + PUBLISH + PERMISSION — PERMISSION is required so the creator
        can manage who else may access the corpus.
        """
        set_permissions_for_obj_to_user(
            user,
            corpus,
            [
                PermissionTypes.CRUD,
                PermissionTypes.PUBLISH,
                PermissionTypes.PERMISSION,
            ],
            request=request,
        )
        cls.log_action("Granted creator permissions on", corpus, user)
