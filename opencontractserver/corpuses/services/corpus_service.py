"""Corpus-row CRUD for the corpus service layer.

``CorpusService`` owns operations on the :class:`Corpus` row itself —
deletion, visibility changes, markdown-description versioning, the grants of its
creator (given at creation, taken back when the creator changes), and the
update-time embedder guard. It also owns the lookup of a corpus by its slugs
(``get_by_slug``).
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
from typing import TYPE_CHECKING, Any, NamedTuple

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, When
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from opencontractserver.constants.corpus_forking import FORK_TITLE_PREFIX
from opencontractserver.constants.discovery import MAX_AMBIGUOUS_CORPUSES_LISTED
from opencontractserver.corpuses.services.visibility import CorpusVisibilityService
from opencontractserver.shared.db_utils import hold_row
from opencontractserver.shared.services.authorization.ethical_walls import walled
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import (
    is_creator,
    site_admin,
)
from opencontractserver.shared.services.authorization.wall_cover import copy_walls
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.shared.slug_utils import (
    ambiguous_slug_message,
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


class Description(NamedTuple):
    """The corpus, which version of its article it has now, and whether that is new."""

    corpus: Corpus
    version: int
    is_new: bool


class CorpusService(BaseService):
    """Corpus-row CRUD and corpus-level permission operations.

    Corpora are read through ``BaseService``. This service owns the *write*
    surface of the corpus row, and the one lookup by slug, because a corpus slug
    alone does not identify a corpus.
    """

    BUSY = "This corpus is still being processed. Try again when it has finished."
    NOT_YOURS_TO_CHANGE = "Corpus not found or you do not have permission to update it."
    NOT_YOURS_TO_DELETE = "Corpus not found or you don't have permission to delete it."
    NOT_YOURS_TO_FORK = "Corpus not found or you don't have permission to fork it."
    NOT_YOURS_TO_PUBLISH = "Corpus not found or you don't have permission"

    @staticmethod
    def claim_lock(corpus_id: Any) -> bool:
        """Lock a corpus for a background job. ``False`` when it is locked already.

        The job unlocks it. ``modified`` tells how old the lock is, see
        ``release_abandoned_corpus_locks``.
        """
        from opencontractserver.corpuses.models import Corpus

        return bool(
            Corpus.objects.filter(pk=corpus_id, backend_lock=False).update(
                backend_lock=True, modified=timezone.now()
            )
        )

    @classmethod
    def get_by_slug(
        cls, user: UserOrAnonymous, slug: str, creator_slug: str | None = None
    ) -> Corpus:
        """The corpus that ``slug`` means to ``user``.

        A slug is unique per creator, so with ``creator_slug`` it names at most
        one corpus. Without it (or with an empty one) several visible corpuses can
        share the slug. The user's own comes first. Other people's are never
        chosen between, because any owner can take a slug that is in use elsewhere.

        Raises:
            Corpus.DoesNotExist: No such corpus is visible to ``user``. The error
                is the same for a hidden corpus as for a missing one.
            Corpus.MultipleObjectsReturned: ``creator_slug`` was left out, several
                corpuses are visible, and none is the user's own. The message
                names each, and no corpus that ``user`` cannot see.
        """
        from opencontractserver.corpuses.models import Corpus

        user_id = getattr(user, "pk", None)
        own = Case(When(creator_id=user_id, then=0), default=1)
        meant = {"slug": slug}
        if creator_slug:
            meant["creator__slug"] = creator_slug
        matches = cls.filter_visible(Corpus, user).filter(**meant)
        # One more than an error lists, to tell whether there are others.
        found = list(
            matches.select_related("creator", "label_set").order_by(
                own, "creator__slug"
            )[: MAX_AMBIGUOUS_CORPUSES_LISTED + 1]
        )
        if not found:
            cls.not_found(user, Corpus.objects.filter(**meant))
            raise Corpus.DoesNotExist("Corpus matching query does not exist.")
        if len(found) > 1 and not is_creator(user, found[0]):
            raise Corpus.MultipleObjectsReturned(
                ambiguous_slug_message(
                    f"Several corpuses share the slug '{slug}'",
                    creator_field="creator_slug",
                    form="creator_slug/corpus_slug",
                    addresses=[
                        format_corpus_address(slug, corpus.creator.slug)
                        for corpus in found
                    ],
                    limit=MAX_AMBIGUOUS_CORPUSES_LISTED,
                )
            )
        cls.opened(user, Corpus, found[0].pk)
        return found[0]

    @classmethod
    def get_by_address(cls, user: UserOrAnonymous, corpus_address: str) -> Corpus:
        """``get_by_slug`` for a ``{creator_slug}/{corpus_slug}`` address."""
        return cls.get_by_slug(user, *parse_corpus_address(corpus_address))

    @classmethod
    def creator_may_change(cls, user: UserOrAnonymous, corpus: Corpus) -> bool:
        """For changes that UPDATE alone does not cover, and only the creator makes.

        A wall or a legal hold stops the creator too.
        """
        change = PermissionTypes.UPDATE
        return cls.owns(user, corpus, change) and not cls.require_permission(
            corpus, user, change
        )

    @classmethod
    def update_description_by_id(
        cls, user: User, corpus_pk: Any, new_content: str
    ) -> ServiceResult[Description]:
        """``update_description`` of the corpus with this ID."""
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.corpuses.services.corpus_documents import (
            CorpusDocumentService,
        )
        from opencontractserver.documents.versioning import calculate_content_version

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(cls.NOT_YOURS_TO_CHANGE)
        written = cls.update_description(user, corpus, new_content)
        if not written.ok:
            return ServiceResult.failure(written.error)
        article = written.value
        if article is None:  # The text is the same as before.
            articles = CorpusDocumentService.get_corpus_caml_articles(user, corpus)
            article = articles.first()
        else:
            # Saving the article has updated what the corpus keeps of it.
            corpus.refresh_from_db()
        version = calculate_content_version(article) if article else 0
        is_new = written.value is not None
        return ServiceResult.success(Description(corpus, version, is_new))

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

        For the creator only, so the history written here has a single
        author. The short ``Corpus.description`` is not reserved for them:
        ``updateCorpus`` changes it for anyone with UPDATE, until the next
        version of the article replaces it.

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

        if not cls.creator_may_change(user, corpus):
            return ServiceResult.failure(cls.NOT_YOURS_TO_CHANGE)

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

        try:
            doc, _status, _path = import_document(
                corpus=corpus,
                path=CAML_ARTICLE_TITLE,
                content=candidate_body.encode("utf-8"),
                user=user,
                file_type=MARKDOWN_MIME_TYPE,
                title=CAML_ARTICLE_TITLE,
                # The corpus creator decides its description, whoever wrote the
                # current one.
                require_update=False,
            )
        except PermissionError:  # A wall or a legal hold around the article itself.
            return ServiceResult.failure(cls.NOT_YOURS_TO_CHANGE)
        if not cls.user_has(doc, user, PermissionTypes.CRUD):
            set_permissions_for_obj_to_user(user, doc, [PermissionTypes.CRUD])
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

        existing = CorpusDocumentService.get_corpus_caml_articles(user, corpus).first()
        if existing is None:
            new_content = build_default_readme_caml(corpus.title, corpus.description)
        else:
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
        """Persist a generated logo to ``corpus.icon``, for the creator only.

        The icon itself is not up to the creator alone: ``updateCorpus`` lets anyone
        with UPDATE upload another one.

        The bytes are written through the configured storage backend
        (LOCAL / S3 / GCP) via ``ContentFile``. Drawing a logo takes a while, so only
        ``icon`` is saved. Returns an empty success result, or a permission failure.
        """
        if not cls.creator_may_change(user, corpus):
            return ServiceResult.failure(cls.NOT_YOURS_TO_CHANGE)

        import uuid

        from django.core.files.base import ContentFile

        ext = (extension or "png").lstrip(".")
        # Short UUID segment so a Celery retry writes a distinct object rather
        # than overwriting (S3) or accumulating storage-suffixed orphans (local).
        filename = f"corpus_logo_{corpus.pk}_{uuid.uuid4().hex[:8]}.{ext}"
        corpus.icon.save(filename, ContentFile(image_bytes), save=False)
        corpus.save(update_fields=["icon", "modified"])
        cls.log_action("Updated icon for", corpus, user)
        return ServiceResult.success(None)

    @classmethod
    def delete_corpus_by_id(cls, user: User, corpus_pk: Any) -> ServiceResult[None]:
        """``delete_corpus`` for the corpus with this ID."""
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(cls.NOT_YOURS_TO_DELETE)
        return cls.delete_corpus(user, corpus)

    @staticmethod
    def can_view_moderators(user, corpus):
        """Assignment grants access to the directory, even with no action powers."""
        return bool(
            getattr(user, "is_authenticated", False)
            and (
                site_admin(user)
                or is_creator(user, corpus)
                or corpus.moderators.filter(user=user).exists()
            )
            and not walled(user, corpus, PermissionTypes.READ)
        )

    @classmethod
    def deletion_error(cls, user: User, corpus: Corpus) -> str:
        """Why ``user`` may not delete a corpus that they can read, or ``""``."""
        if corpus.is_personal:
            return (
                "Cannot delete your personal 'My Documents' corpus. "
                "This corpus is automatically managed and stores your "
                "uploaded documents."
            )

        # User-lock check: the lock holder (or a superuser, via the
        # ``require_permission`` gate below) may proceed even on a
        # backend-held lock so users can abandon stalled corpora.
        if cls.is_locked_by_other(user, corpus):
            return "Specified object is locked by another user. Cannot be deleted."

        error = cls.require_permission(
            corpus,
            user,
            PermissionTypes.DELETE,
            error_message=cls.NOT_YOURS_TO_DELETE,
        ) or cls.require_deletable(corpus, user)
        memory = corpus.memory_document
        if not error and memory is not None:
            if walled(user, memory, PermissionTypes.DELETE):
                cls.refused(user, memory, PermissionTypes.DELETE)
                error = "The shared memory of this corpus has to be kept."
        return error

    @classmethod
    def delete_corpus(
        cls,
        user: User,
        corpus: Corpus,
    ) -> ServiceResult[None]:
        """Delete a corpus, unless ``deletion_error`` says why not.

        Callers MUST have already gated corpus READ.

        The corpus's documents stay, as standalone documents. Its shared
        memory is not one of them and is deleted with it. What the corpus
        knows about a document goes too (where it was filed, its summaries,
        relationships and metadata), so a legal hold on one of them keeps the
        corpus.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import Document

        if error := cls.deletion_error(user, corpus):
            return ServiceResult.failure(error)
        memory = corpus.memory_document

        cls.log_action("Deleting", corpus, user)
        try:
            with transaction.atomic():
                # Before its extracts, as in everything else that changes both.
                hold_row(Corpus.objects.filter(pk=corpus.pk))
                corpus.delete()
                # Deleting a document deletes later versions of it. A memory
                # has one only if someone once uploaded a file over it, and
                # that file is theirs to keep.
                if memory is not None:
                    Document.objects.filter(pk=memory.pk, children=None).delete()
        except ProtectedError:
            return ServiceResult.failure(
                "Corpus cannot be deleted while retained records reference it."
            )
        return ServiceResult.success(None)

    @classmethod
    def lock_current(cls, corpus: Corpus) -> ServiceResult[Corpus]:
        """The row of ``corpus`` as it is now, locked until the transaction ends.

        For a request that checked ``corpus`` and is about to save it. An upload can
        hold the row for long and give it another label set, which saving the older
        copy would undo. Fails if the corpus was locked, published or made private
        meanwhile, since that changes what the request may do.
        """
        from opencontractserver.corpuses.models import Corpus

        current = Corpus.objects.select_for_update().get(pk=corpus.pk)
        if current.backend_lock or current.is_public != corpus.is_public:
            return ServiceResult.failure(
                "This corpus was locked, published or made private meanwhile. Try again."
            )
        return ServiceResult.success(current)

    @classmethod
    def set_visibility_by_id(
        cls, user: User, corpus_pk: Any, is_public: bool
    ) -> ServiceResult[str]:
        """``set_visibility`` of the corpus with this ID."""
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None:
            return ServiceResult.failure(cls.NOT_YOURS_TO_PUBLISH)
        return cls.set_visibility(user, corpus, is_public)

    @classmethod
    def set_visibility(
        cls,
        user: User,
        corpus: Corpus,
        is_public: bool,
    ) -> ServiceResult[str]:
        """Change a corpus's public/private visibility.

        Requires PERMISSION on the corpus (changing visibility escalates
        access, so it is gated more strictly than UPDATE). Callers MUST have
        already gated corpus READ. The success value is the user-facing
        status message. ``CorpusVisibilityService`` holds the rules for what
        changes along with the corpus.
        """
        error = cls.require_permission(
            corpus,
            user,
            PermissionTypes.PERMISSION,
            error_message=cls.NOT_YOURS_TO_PUBLISH,
        )
        if error:
            return ServiceResult.failure(error)

        if corpus.is_public and is_public:
            return ServiceResult.success("Corpus is already public")

        if corpus.is_public:
            # Takes effect at once, also while a job has the corpus locked.
            corpus.is_public = False
            corpus.save(update_fields=["is_public"])
            cls.log_action("Made private", corpus, user)
            return ServiceResult.success("Corpus is now private")

        # A private corpus is locked while its publication is queued. Reporting
        # "already private" then would be true for a moment only.
        if corpus.backend_lock:
            return ServiceResult.failure(cls.BUSY)
        if not is_public:
            return ServiceResult.success("Corpus is already private")

        try:
            CorpusVisibilityService.check_publication(corpus)
        except ValidationError as conflict:
            return ServiceResult.failure(str(conflict.message))

        rows = type(corpus).objects.filter(pk=corpus.pk)
        with transaction.atomic():
            # So nobody chooses another label set after the check.
            current = cls.lock_current(corpus).value
            if current is None:
                return ServiceResult.failure(cls.BUSY)
            error = CorpusVisibilityService.label_set_error(
                user, current, current.label_set
            )
            if error:
                return ServiceResult.failure(error)
            # Claims the lock, so of two concurrent requests only one publishes.
            # ``make_corpus_public`` releases it.
            if not cls.claim_lock(corpus.pk):
                return ServiceResult.failure(cls.BUSY)

        # Imported locally to avoid a circular import: the tasks module
        # imports from the corpuses package at module load time.
        from opencontractserver.tasks.permissioning_tasks import (
            make_corpus_public_task,
        )

        # Dispatch at commit: the worker must see the lock, and a rolled-back
        # request must not publish anything.
        # It checks the publisher again, who may have lost the right by then.
        publication = {"corpus_id": corpus.pk, "publisher_id": user.pk}

        def dispatch() -> None:
            try:
                make_corpus_public_task.si(**publication).apply_async()
            except Exception:
                rows.update(backend_lock=False)
                raise

        transaction.on_commit(dispatch)
        cls.log_action("Made public", corpus, user)
        return ServiceResult.success(
            "Making corpus public. This may take a moment for large corpuses."
        )

    @classmethod
    def fork(
        cls, user: User, corpus_pk: Any, *, preferred_embedder: str | None = None
    ) -> ServiceResult[Corpus]:
        """Copy a corpus that ``user`` can read, for themselves.

        ``fork_corpus`` fills the copy when the transaction has ended. With another
        embedder its documents are embedded anew as they are added (issue #437).
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.tasks import fork_corpus
        from opencontractserver.utils.corpus_collector import collect_corpus_objects

        source = cls.get_or_none(Corpus, corpus_pk, user)
        if source is None:
            return ServiceResult.failure(cls.NOT_YOURS_TO_FORK)
        if error := cls.embedder_error(preferred_embedder):
            return ServiceResult.failure(error)
        contents = collect_corpus_objects(source, include_metadata=True)
        fork = cls.create_fork(user, source, preferred_embedder=preferred_embedder)

        def fill() -> None:
            fork_corpus.si(
                fork.pk,
                contents.document_ids,
                contents.label_set_id,
                contents.annotation_ids,
                contents.folder_ids,
                contents.relationship_ids,
                user.pk,
                contents.metadata_column_ids,
                contents.metadata_datacell_ids,
            ).apply_async()

        transaction.on_commit(fill)
        return ServiceResult.success(fork)

    @classmethod
    def create_fork(
        cls,
        user: User,
        source: Corpus,
        *,
        preferred_embedder: str | None = None,
    ) -> Corpus:
        """Create the locked, empty corpus that ``fork_corpus`` then fills.

        The fork takes over the source's settings, not its standing: it starts
        private, with no votes, no lock, and none of the rows that belong to
        the source alone. Its owner publishes it like any other corpus. The people
        whom an ethical wall keeps from the source are kept from the fork.
        Callers MUST have already gated READ on ``source``.
        """
        from opencontractserver.agents.models import AgentConfiguration
        from opencontractserver.corpuses.models import Corpus

        fork = Corpus.objects.get(pk=source.pk)
        fork.pk = None
        fork.slug = ""  # ``save`` generates a new one.
        fork.title = f"{FORK_TITLE_PREFIX}{fork.title}"
        fork.creator = user
        fork.parent_id = source.pk
        fork.is_public = False
        fork.is_personal = False
        fork.user_lock = None
        fork.error = False
        fork.upvote_count = fork.downvote_count = fork.score = 0
        fork.created = timezone.now()
        fork.readme_caml_document = None
        fork.memory_document = None
        fork.label_set = None  # ``fork_corpus`` installs a copy.
        if (
            fork.default_agent is not None
            and fork.default_agent.scope != AgentConfiguration.SCOPE_GLOBAL
        ):
            fork.default_agent = None
        if preferred_embedder:
            fork.preferred_embedder = preferred_embedder
        # Shown as loading until ``fork_corpus`` has copied the contents.
        fork.backend_lock = True
        with transaction.atomic():
            fork.save()
            # Nobody gets around a wall by reading a copy.
            copy_walls(Corpus, {source.pk: fork.pk})
            set_permissions_for_obj_to_user(user, fork, [PermissionTypes.CRUD])
        return fork

    @staticmethod
    def embedder_error(path: str | None) -> str:
        """Why no corpus can choose this embedder, or ``""``.

        It has to be one that this installation has, and administrators choose which
        of them it uses.
        """
        from opencontractserver.documents.models import PipelineSettings
        from opencontractserver.pipeline.base.embedder import BaseEmbedder
        from opencontractserver.pipeline.utils import get_component_by_name

        if not path:
            return ""
        try:
            component = get_component_by_name(path)
        except Exception:  # No such module or class.
            component = None
        if component is None:
            return f"Embedder '{path}' not found in the registry."
        if not issubclass(component, BaseEmbedder):
            return f"'{path}' is not an embedder component."
        if not PipelineSettings.get_instance().is_component_enabled(path):
            return f"Embedder '{path}' is not enabled."
        return ""

    @classmethod
    def re_embed(
        cls, user: User, corpus_pk: Any, new_embedder: str
    ) -> ServiceResult[int | None]:
        """Give a corpus another embedder, and its annotations new embeddings.

        Only its creator does. The value is ``None`` if the corpus had a different one. If
        it has this embedder already, the value is the number of annotations that an
        earlier run did not get to: the task goes on with them, and is not queued for 0.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.tasks.corpus_tasks import reembed_corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None or not cls.creator_may_change(user, corpus):
            return ServiceResult.failure("Corpus not found")
        if not new_embedder:
            return ServiceResult.failure("Name the new embedder.")
        if error := cls.embedder_error(new_embedder):
            return ServiceResult.failure(error)
        # The task sets the preferred embedder before it dispatches capped batches, so
        # only a retry needs to check whether there is still work to do.
        outstanding = None
        if corpus.preferred_embedder == new_embedder:
            outstanding = cls.count_annotations_missing_embeddings(corpus, new_embedder)
            if not outstanding:
                return ServiceResult.success(0)
        # Of two requests at once, one gets the lock. The task releases it.
        if not cls.claim_lock(corpus.pk):
            return ServiceResult.failure(
                "Corpus is currently locked by another operation. "
                "Please wait for it to complete."
            )
        transaction.on_commit(
            lambda: reembed_corpus.delay(
                corpus_id=corpus.pk,
                new_embedder_path=new_embedder,
                user_id=user.pk,
            )
        )
        return ServiceResult.success(outstanding)

    @classmethod
    def embedder_change_error(
        cls, user: User, corpus_pk: Any, new_embedder: str
    ) -> str:
        """``assert_embedder_change_allowed``, before an update of the corpus.

        ``""`` for whoever may not change it: the update itself refuses them.
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user)
        if corpus is None or not cls.user_has(corpus, user, PermissionTypes.UPDATE):
            return ""
        return cls.assert_embedder_change_allowed(corpus, new_embedder)

    @classmethod
    def assert_embedder_change_allowed(
        cls,
        corpus: Corpus,
        new_embedder: str | None,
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
        only followed ``document_id`` would see nearly nothing. For jobs: it asks
        nobody's rights. ``AnnotationService.get_corpus_annotations`` does.
        """
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import Document, DocumentPath
        from opencontractserver.shared.QuerySets import on_documents

        live = DocumentPath.objects.live(corpus=corpus)
        documents = Document.objects.filter(pk__in=live.values("document"))
        return Annotation.objects.filter(on_documents(documents)).distinct()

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
        )
        cls.log_action("Granted creator permissions on", corpus, user)

    @classmethod
    def withdraw_creator_permissions(
        cls, former_creator_id: int, corpus: Corpus
    ) -> None:
        """Take back what somebody was granted on a corpus that is no longer theirs.

        ``Corpus.save`` calls this when the creator changes. The new one needs no grants.
        Nothing tells those that came with the role from any that were meant to outlast
        it, so all of them go. Grants to groups stay, and the corpus can be shared again.
        """
        set_permissions_for_obj_to_user(former_creator_id, corpus, [])


also_decides(
    "corpuses.Corpus",
    "write its description, have a logo drawn and embed it anew",
    "corpuses/services/corpus_service.py::creator_may_change",
    CorpusService.creator_may_change,
)
also_decides(
    "corpuses.Corpus",
    "delete it, with what it knows about its documents",
    "corpuses/services/corpus_service.py::deletion_error",
    lambda user, corpus: CorpusService.user_has(corpus, user, PermissionTypes.READ)
    and not CorpusService.deletion_error(user, corpus),
)
also_decides(
    "corpuses.Corpus",
    "see its moderators",
    "corpuses/services/corpus_service.py::can_view_moderators",
    CorpusService.can_view_moderators,
)
