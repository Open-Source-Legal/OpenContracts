"""Annotations: queries with inherited parent rights and independent source privacy, and
where somebody may add or delete one.
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Optional

from django.db import transaction
from django.db.models import (
    Count,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
)

from opencontractserver.annotations.services.label_service import LabelService
from opencontractserver.constants.annotations import (
    ANNOTATION_TEXT_SEARCH_DEFAULT_LIMIT,
    OC_URL_LABEL,
    OC_URL_LABEL_COLOR,
    OC_URL_LABEL_DESCRIPTION,
    OC_URL_LABEL_ICON,
)
from opencontractserver.extracts.services.extract_service import ExtractService
from opencontractserver.shared.db_utils import MALFORMED_KEY
from opencontractserver.shared.QuerySets import is_live, on_documents
from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.annotation_rights import (
    parent_rights,
)
from opencontractserver.shared.services.authorization.annotations import (
    attached_count,
    corpus_rows,
    creation_paths,
    document_rows,
    rows_in_corpus,
)
from opencontractserver.shared.services.authorization.corpuses import (
    active_paths,
    covered_documents,
    readable_paths,
)
from opencontractserver.shared.services.authorization.parents import row_by_id
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import AnnotationFilterMode, PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document


class AnnotationService(BaseService):
    """
    Optimized annotation queries with permission filtering.
    Direct database queries without caching.

    Permission model:
    - Active membership can supply READ within a readable corpus.
    - Inherited READ never supplies an independent write grant.
    - Structural annotations always have READ permission if document is readable
    """

    NOT_FOUND = "Annotation not found or you do not have permission to access it"
    PLACE_NOT_FOUND = (
        "Document or corpus not found, or you do not have permission to annotate it."
    )

    @classmethod
    def creation_parents(
        cls, user: Any, corpus_pk: Any, document_pk: Any
    ) -> "tuple[Document, Corpus] | None":
        """Load both authorized parents in one query, without document fan-outs.

        A refusal is recorded on the document, whichever of the two is the reason.
        """
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import Document

        try:
            path = (
                creation_paths(user, corpus_pk)
                .filter(document_id=document_pk)
                .select_related("document", "corpus")
                .first()
            )
        except MALFORMED_KEY:
            return None
        if path is None:
            filed = active_paths(corpus_pk).values("document_id")
            among = Document.objects.filter(pk__in=filed)
            cls.refused(
                user, Document, PermissionTypes.CREATE, pk=document_pk, among=among
            )
            cls.went_without(user, Document, [document_pk])
            cls.went_without(user, Corpus, [corpus_pk])
            return None
        return path.document, path.corpus

    @classmethod
    def valid_endpoints(
        cls, user: Any, document: Any, corpus: Any, ids: Iterable[Any]
    ) -> bool:
        """A relationship may link visible annotations in its own document scope."""
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import Document

        if document is None or corpus is None:
            return False
        ids = set(ids)
        here = rows_in_corpus(
            Annotation, user, corpus.pk, Document.objects.filter(pk=document.pk)
        )
        visible = cls.filter_visible(Annotation, user).filter(
            pk__in=here.filter(pk__in=ids)
        )
        if visible.count() == len(ids):
            return True
        cls.went_without(user, Annotation, ids)
        return False

    @staticmethod
    def count_attached(user, corpus_pk) -> int:
        """``attached_count`` of one corpus."""
        from opencontractserver.corpuses.models import Corpus

        corpus = Corpus.objects.without_tree_fields().filter(pk=corpus_pk)
        return (
            corpus.annotate(_n=attached_count(user)).values_list("_n", flat=True).get()
        )

    @classmethod
    def export_rows(cls, model, user, corpus_id, analysis_ids, mode):
        """Select labels and their rows from the same live, source-visible scope."""
        from opencontractserver.analyzer.models import Analysis

        mode = AnnotationFilterMode(mode)
        rows = corpus_rows(model, user, corpus_id).filter(corpus_id=corpus_id)
        manual = Q(analysis__isnull=True)
        if mode == AnnotationFilterMode.CORPUS_LABELSET_ONLY:
            return rows.filter(manual)

        # The analysis field selects a mode independently of created_by_analysis,
        # which controls source privacy even for annotations in manual mode.
        selected = Q(
            analysis__in=cls.filter_visible(Analysis, user).filter(
                analyzed_corpus_id=corpus_id, pk__in=analysis_ids or []
            )
        )
        if mode == AnnotationFilterMode.CORPUS_LABELSET_PLUS_ANALYSES:
            selected |= manual
        return rows.filter(selected)

    @classmethod
    def place_for(
        cls,
        user: Any,
        corpus_pk: Any,
        document_pk: Any,
        *,
        label_pk: Any = None,
        to_ensure: tuple[str, str] | None = None,
    ) -> "tuple[Document, Corpus] | None":
        """The document and the corpus, if ``user`` may add something there with a label.

        It takes what ``creation_parents`` asks for, and a label that ``user`` can read or
        that the corpus has in its set. ``to_ensure`` is the text and the type of one that
        the corpus gets if it is missing. Then ``user`` has to be able to add it.
        """
        parents = cls.creation_parents(user, corpus_pk, document_pk)
        if parents is None:
            return None
        corpus = parents[1]
        if to_ensure is None:
            has_label = LabelService.can_use_label(user, corpus, label_pk)
        else:
            has_label = LabelService.can_ensure_label(user, corpus, *to_ensure)
        return parents if has_label else None

    @classmethod
    def create(
        cls,
        user: Any,
        *,
        corpus_pk: Any,
        document_pk: Any,
        label_pk: Any,
        **fields: Any,
    ) -> "ServiceResult[Annotation]":
        """Annotate a document in a corpus (``place_for``). ``fields`` are the others."""
        from opencontractserver.annotations.models import Annotation

        place = cls.place_for(user, corpus_pk, document_pk, label_pk=label_pk)
        if place is None:
            return ServiceResult.failure(cls.PLACE_NOT_FOUND)
        document, corpus = place
        annotation = Annotation.objects.create(
            corpus_id=corpus.pk,
            document_id=document.pk,
            annotation_label_id=label_pk,
            creator=user,
            **fields,
        )
        return ServiceResult.success(annotation)

    @classmethod
    def create_link(
        cls,
        user: Any,
        *,
        corpus_pk: Any,
        document_pk: Any,
        annotation_type: str,
        link_url: str,
        **fields: Any,
    ) -> "ServiceResult[Annotation]":
        """Make a passage a link to ``link_url``.

        PDF and text documents each have a label of their own for that, because
        ``annotation_type`` is the type of the label as well.
        """
        from opencontractserver.annotations.models import Annotation

        place = cls.place_for(
            user, corpus_pk, document_pk, to_ensure=(OC_URL_LABEL, annotation_type)
        )
        if place is None:
            return ServiceResult.failure(cls.PLACE_NOT_FOUND)
        document, corpus = place
        with transaction.atomic():
            label = corpus.ensure_label_and_labelset(
                label_text=OC_URL_LABEL,
                creator_id=user.pk,
                label_type=annotation_type,
                color=OC_URL_LABEL_COLOR,
                icon=OC_URL_LABEL_ICON,
                description=OC_URL_LABEL_DESCRIPTION,
            )
            annotation = Annotation.objects.create(
                corpus_id=corpus.pk,
                document_id=document.pk,
                annotation_label_id=label.pk,
                creator=user,
                annotation_type=annotation_type,
                link_url=link_url,
                **fields,
            )
        return ServiceResult.success(annotation)

    @classmethod
    def delete(cls, user: Any, annotation_pk: Any) -> ServiceResult[None]:
        """Delete an annotation, unless something that has to stay would go with it."""
        from opencontractserver.annotations.models import Annotation

        annotation = cls.get_or_none(
            Annotation, annotation_pk, user, PermissionTypes.DELETE
        )
        if annotation is None:
            return ServiceResult.failure(cls.NOT_FOUND)
        if kept := cls.require_deletable(annotation, user):
            return ServiceResult.failure(kept)
        annotation.delete()
        return ServiceResult.success(None)

    @staticmethod
    def _is_filed_in(document_id: int, corpus_id: int, *, current: bool) -> bool:
        """Whether the document is in the corpus, or with ``current=False`` was."""
        from opencontractserver.documents.models import DocumentPath

        paths = DocumentPath.objects.filter(
            document_id=document_id, corpus_id=corpus_id, is_deleted=False
        )
        return (paths.filter(is_current=True) if current else paths).exists()

    @classmethod
    def get_document_annotations(
        cls,
        document_id: int,
        user,
        corpus_id: Optional[int] = None,
        pages: Optional[list[int]] = None,
        analysis_id: Optional[int] = None,
        extract_id: Optional[int] = None,
        structural: Optional[bool] = None,  # Filter for structural annotations
        check_current_version: bool = True,  # NEW: Check if document is current and has active path
    ) -> QuerySet:
        """
        Get annotations with permission filtering and optimized queries.
        Permissions are computed at document+corpus level and applied to all annotations.

        IMPORTANT: Returns annotations from BOTH:
        1. Direct document annotations (document FK) - corpus-specific annotations
        2. Structural annotations via document's structural_annotation_set (structural_set FK) - shared annotations

        The permission check, the parent ``Document`` fetch, and the
        ``Corpus`` fetch are cached for the lifetime of the request, so
        sibling resolvers (``allAnnotations`` / ``allRelationships`` /
        ``docAnnotations``) don't repeat the work for the same
        ``(user, document, corpus)`` tuple.
        """
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import Document

        # Computed once per request.
        rights = parent_rights(user, document_id, corpus_id)
        # No read permission = no annotations
        if not rights.read:
            return Annotation.objects.none()

        # Check the document's path into this corpus (version awareness).
        #
        # The linkage check is NOT optional: ``parent_rights``
        # accepts independent document and corpus READ. Those two grants
        # would otherwise read annotations scoped to a corpus the document was
        # never part of. ``check_current_version`` only decides *which* path
        # counts — the live one, or any surviving one for historical reads.
        if corpus_id:
            if not cls._is_filed_in(
                document_id, corpus_id, current=check_current_version
            ):
                # Document is deleted, superseded, or never lived in this corpus
                return Annotation.objects.none()

        # The request has looked it up already, with its structural set.
        document = row_by_id(Document, document_id)
        if document is None:
            return Annotation.objects.none()

        qs = document_rows(
            Annotation,
            document,
            corpus_id,
            user,
            structural=structural,
            analysis_id=analysis_id,
        )
        if pages:
            qs = qs.filter(page__in=pages)

        if extract_id is not None:
            datacell_annotation_ids = ExtractService.extract_annotation_ids(
                user, extract_id, document_id
            )
            qs = qs.filter(id__in=datacell_annotation_ids)

        # No ``Count("user_feedback")`` or ``distinct()`` here: both cost a sort
        # over every returned annotation, and the filters above add no joins
        # that could duplicate rows.
        from opencontractserver.feedback.services import UserFeedbackService

        qs = qs.select_related(
            "annotation_label", "creator", "analysis"
        ).prefetch_related(UserFeedbackService.prefetch_visible(user))
        # Without a corpus, nobody has asked where the document is filed.
        current = corpus_id is not None and (
            check_current_version
            or cls._is_filed_in(document_id, corpus_id, current=True)
        )
        return cls.checked(qs, user, current=current)

    @classmethod
    def get_extract_annotation_summary(
        cls, document_id: int, extract_id: int, user
    ) -> dict:
        """
        Get summary of annotations used in specific extract.
        """
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.extracts.services.extract_service import ExtractService

        allowed, extract = ExtractService.check_extract_permission(user, extract_id)
        if (
            not allowed
            or not extract
            or not parent_rights(user, document_id, extract.corpus_id).read
        ):
            return {
                "total_source_annotations": 0,
                "by_label": {},
                "pages_with_sources": [],
            }

        # Whoever cannot see the cells of this document does not see what they quote.
        source_annotation_ids = ExtractService.extract_annotation_ids(
            user, extract_id, document_id
        )

        # A cell's source links do not grant access to other documents or corpora.
        from opencontractserver.documents.models import Document

        annotations = cls.filter_visible(Annotation, user).filter(
            on_documents(Document.objects.filter(pk=document_id)),
            id__in=source_annotation_ids,
        )
        if extract.corpus_id is not None:
            annotations = annotations.filter(
                Q(corpus_id=extract.corpus_id) | Q(corpus__isnull=True)
            )

        summary = {
            "total_source_annotations": annotations.count(),
            "by_label": {},
            "pages_with_sources": list(
                annotations.values_list("page", flat=True).distinct().order_by("page")
            ),
        }

        # Count by label
        label_counts = annotations.values("annotation_label__text").annotate(
            count=Count("id")
        )

        summary["by_label"] = {
            item["annotation_label__text"]: item["count"]
            for item in label_counts
            if item["annotation_label__text"]
        }

        return summary

    @classmethod
    def get_label_distribution_for_corpus(
        cls,
        corpus,
        visible_doc_ids,
        top_n: int,
        exclude_label_prefix: Optional[str] = None,
        *,
        user: Any,
    ) -> list[dict]:
        """Top-N annotation-label distribution across a corpus's visible docs.

        Powers the ``corpusIntelligenceAggregates`` resolver's label panel.
        Callers supply ``visible_doc_ids`` (a values queryset from a
        permission-filtered Document queryset) so the visibility decision is
        made once at the call site and the ``__in`` clauses below push
        subqueries to SQL rather than materialising ids into Python.

        ``user`` engages the ``created_by_*`` privacy gate (2026-06 audit):
        without it, label names and counts of analysis-/extract-private
        annotations leaked into the aggregate for viewers who could not see
        the rows themselves. The parameter is REQUIRED and keyword-only —
        omission is a ``TypeError`` at the call site, never a silent
        under-count. Passing an explicit ``None`` (or ``AnonymousUser``)
        yields the most restrictive anonymous shape: public analyses only,
        no extracts. (Current callers: the ``corpusIntelligenceAggregates``
        resolver in ``config/graphql/corpus_queries.py`` and the privacy
        regression tests.)

        Args:
            corpus: The (already permission-checked) Corpus instance.
            visible_doc_ids: Queryset of visible document ids in the corpus.
            top_n: Number of labels to return, most frequent first.
            exclude_label_prefix: When set, labels whose text starts with this
                prefix are excluded (e.g. the reserved ``OC_`` namespace).

        Returns:
            List of ``{"annotation_label__text", "annotation_label__color",
            "count"}`` dicts ordered by descending count.
        """
        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import Document

        documents = Document.objects.filter(pk__in=visible_doc_ids)
        qs = rows_in_corpus(Annotation, user, corpus.pk, documents).exclude(
            annotation_label__isnull=True
        )
        if exclude_label_prefix:
            qs = qs.exclude(annotation_label__text__startswith=exclude_label_prefix)
        return list(
            qs.values("annotation_label__text", "annotation_label__color")
            .annotate(count=Count("id"))
            .order_by("-count")[:top_n]
        )

    @classmethod
    def get_corpus_annotations(
        cls,
        corpus_id: int,
        user,
        structural: Optional[bool] = None,
        analysis_isnull: Optional[bool] = None,
    ) -> QuerySet:
        """
        Get annotations for a corpus with proper permission filtering.
        Handles BOTH document-attached AND structural annotations correctly.

        This method is for corpus-wide queries where no specific document_id is provided.
        It properly includes structural annotations which have:
        - document_id = NULL (linked via structural_set instead)
        - corpus_id = NULL (shared across corpuses via structural_set)

        Permission model:
        - User must have READ permission on corpus
        - Annotations are filtered to only those on documents user can see
        - Structural annotations are included if their structural_set is linked
          to any visible document in the corpus

        Args:
            corpus_id: The corpus ID to query annotations for
            user: The requesting user
            structural: Optional filter for structural annotations (True/False/None)
            analysis_isnull: Optional filter for analysis field (True=manual only)

        Returns:
            QuerySet of annotations with permission filtering applied
        """
        from opencontractserver.annotations.models import Annotation

        qs = corpus_rows(Annotation, user, corpus_id)

        # Apply optional filters
        if structural is not None:
            qs = qs.filter(structural=structural)
        if analysis_isnull is not None:
            qs = qs.filter(analysis__isnull=analysis_isnull)

        return cls.checked(qs, user)

    @classmethod
    def structural_document_prefetch(
        cls,
        *,
        user: Any,
        corpus_id: Optional[int] = None,
        document_id: int | set[int] | None = None,
    ) -> Prefetch:
        """Build the ``structural_set__documents`` prefetch consumed by
        ``AnnotationType.resolve_document`` and ``AnnotationType.resolve_corpus``.

        Structural annotations carry ``document_id=NULL`` and reach their
        document only through the shared ``structural_set``. A
        ``StructuralAnnotationSet`` is deduplicated by content hash and is
        therefore shared across documents AND corpuses, so an *unscoped*
        resolution (``structural_set.documents.first()``) returns an
        arbitrary member of the set — typically the standalone import source
        (which has no path in any corpus) or a copy living in a different
        corpus. In the corpus annotation cards that produces a card that
        either names the wrong document or fails to deep-link into the
        corpus being viewed.

        Scoping the prefetch to the current context makes
        ``resolve_document`` return the context-local copy. Mirrors the
        corpus-scoped structural lookup in
        ``opencontractserver/mcp/tools.py::search_corpus``.

        ``document_id`` takes precedence over ``corpus_id`` so the
        document-knowledge-base view (which always passes a document, and
        often a corpus too) resolves to the *exact* document being viewed,
        while the corpus annotation cards (document_id=None) fall back to
        the corpus-local copy.

        The prefetch is ALSO scoped to documents ``user`` may READ, by themselves
        or, without a ``corpus_id``, through any corpus (``readable_paths``). A
        ``StructuralAnnotationSet`` is content-hash deduplicated and therefore shared across documents
        AND owners, so an unscoped prefetch can surface a private copy owned
        by another user. Filtering here means ``resolve_document`` never has
        to re-gate per row — the visibility check runs once when the prefetch
        is evaluated for the whole page. ``user`` is required (keyword-only)
        so a caller cannot accidentally build an un-gated prefetch.

        Args:
            user: The requesting user, who may read the prefetched documents.
            corpus_id: When set (and no ``document_id``), restrict the
                prefetched documents to those with a current, non-deleted
                path in this corpus.
            document_id: When set, restrict to exactly this document — the
                document being viewed — or to the documents of a set of IDs.

        Returns:
            A ``Prefetch`` for ``structural_set__documents`` whose queryset is
            scoped to the supplied context and ordered deterministically by
            ``slug`` (the tie-break when a structural set maps to more than
            one in-scope document, matching ``search_corpus``). Each document
            carries ``viewed_corpus_id``: the requested corpus, or else one that
            the document is in and ``user`` may read.
        """
        from opencontractserver.shared.Managers import _apply_document_prefetches

        viewed_corpus: Value | Subquery
        # Outside a corpus, or for an explicit document, READ of its own counts as
        # well. A different corpus never supplies READ inside this one.
        if corpus_id is not None:
            viewed_corpus = Value(corpus_id)
            covered = covered_documents(user, corpus_id, own=document_id is not None)
        else:
            paths = readable_paths(user)
            of_document = paths.filter(document_id=OuterRef("pk")).order_by("pk")
            viewed_corpus = Subquery(of_document.values("corpus_id")[:1])
            covered = covered_documents(user, own=True)
        documents = _apply_document_prefetches(covered, user)
        if document_id is not None:
            wanted = document_id if isinstance(document_id, set) else {document_id}
            documents = documents.filter(pk__in=wanted)
        return Prefetch(
            "structural_set__documents",
            queryset=documents.annotate(viewed_corpus_id=viewed_corpus).order_by(
                "slug"
            ),
        )

    @classmethod
    def search_corpus_annotation_text(
        cls,
        *,
        corpus_id: int,
        user,
        phrase: str,
        document_id: Optional[int] = None,
        limit: int = ANNOTATION_TEXT_SEARCH_DEFAULT_LIMIT,
        exclude_label_texts: Optional[Iterable[str]] = None,
    ) -> QuerySet:
        """Find corpus annotations whose text contains ``phrase``, tightest first.

        The permission-filtered, *citeable* counterpart to
        ``search_exact_text_as_sources``: that tool re-derives matches from the
        PAWLS/text layer and returns synthetic negative ids, which cannot be
        cited or linked to anything. This returns the real ``Annotation`` rows
        that contain the phrase, so the caller gets a durable anchor id it can
        attribute with (see the deep-research ``find_citable_passages`` tool,
        issue #2201).

        Visibility is delegated wholesale to ``get_corpus_annotations`` —
        corpus READ plus per-document visibility plus the analysis/extract
        privacy gate — so this adds no permission logic of its own.

        Ordering is by ``raw_text`` length ascending: the shortest annotation
        containing the phrase is the most pinpoint anchor, which is exactly what
        the citation-discipline rules (#2180) ask for. ``id`` breaks ties so
        results are deterministic.

        ``limit`` is an ordinary cap: at most that many rows, and ``limit=0``
        yields none. A negative value is treated as zero rather than reaching
        the queryset, where Django rejects negative slicing. A caller that must
        never show an empty page for a phrase that did match owns that rule and
        should floor its own argument — the deep-research tool does, since
        "no citable passage" is a message it wants to phrase itself.

        ``exclude_label_texts`` drops annotations carrying any of the given
        ``annotation_label.text`` values, matched case-insensitively. Callers use
        it to keep whole categories of anchor out of the results — the
        deep-research tool passes the section-header labels so a bare
        ``ITEM 1A. RISK FACTORS`` is never offered as a citable passage (#2180).
        Note this is keyed on the LABEL, never on ``Annotation.structural``:
        the parsing pipeline marks its entire layout layer structural, so
        filtering on that flag would drop nearly every body passage while
        keeping the bookmark-derived headers, which are ``structural=False``.

        ``raw_text__icontains`` is index-backed: annotations migration 0074 adds
        a pg_trgm GIN index on ``Annotation.raw_text`` precisely so ILIKE
        substring lookups don't degrade to a sequential scan. The exception is a
        ``phrase`` under three characters, which has no full trigram to look up
        and falls back to a scan. Callers passing model-supplied text should
        know that; it is not worth a length floor here, since a one- or
        two-character phrase makes a useless anchor anyway and the caller's row
        cap bounds what comes back.
        """
        from django.db.models.functions import Length

        from opencontractserver.annotations.models import Annotation
        from opencontractserver.documents.models import Document

        phrase = (phrase or "").strip()
        if not phrase:
            return Annotation.objects.none()

        qs = cls.get_corpus_annotations(corpus_id, user).filter(
            raw_text__icontains=phrase
        )
        if document_id is not None:
            # A structural annotation carries ``document_id=None`` and reaches
            # its document through the shared ``structural_set``, so filtering
            # the column alone matches nothing in a structurally-annotated
            # corpus — which is every authority corpus. The symptom is not an
            # error: every scoped lookup simply reports "no passage contains
            # X", and a research agent burns its whole token budget retrying
            # with shorter and shorter phrases. Same root cause as the
            # document-less cross-corpus hits in
            # ``llms/tools/core_tools/multi_corpus.py``.
            qs = qs.filter(on_documents(Document.objects.filter(pk=document_id)))
        if exclude_label_texts:
            excluded = Q()
            for label_text in exclude_label_texts:
                excluded |= Q(annotation_label__text__iexact=label_text)
            # ``annotation_label`` is nullable, and a negated lookup across a
            # nullable FK drops the NULL-label rows too (SQL three-valued
            # logic: ``NOT (NULL = 'x')`` is NULL, not TRUE). Re-admit them
            # explicitly so excluding a header label never silently costs us
            # every unlabelled passage. One combined Q rather than a chain of
            # ``exclude()`` calls, so this stays a single condition however
            # many labels the caller passes.
            qs = qs.filter(~excluded | Q(annotation_label__isnull=True))
        return qs.select_related("document", "annotation_label").order_by(
            Length("raw_text"), "id"
        )[: max(0, int(limit))]

    @classmethod
    def resolve_owned_document(
        cls, *, document_id: int, user: Any, corpus_id: int | None = None
    ) -> Any:
        """Permission-gated fallback fetch of a non-structural annotation's document.

        ``AnnotationType.resolve_document`` returns ``self.document`` directly
        when the FK was ``select_related`` (the normal, hot path — see the
        caller). This method backs the defensive fallback for callers that
        fetched the ``Annotation`` without ``select_related("document")``:
        annotation READ visibility is inherited from the document, so any
        annotation that reached the resolver already implies document READ,
        but the permission-scoped fetch here re-derives that instead of
        trusting an un-checked FK traversal.

        Args:
            document_id: ``Annotation.document_id`` of the owning document.
            user: The requesting user; the result is intersected with
                ``Document.objects.visible_to_user``.

        Returns:
            The ``Document``, or ``None`` if it is not visible to ``user``.
        """
        from opencontractserver.documents.models import Document

        documents = cls.filter_visible(Document, user, corpus_id=corpus_id)
        return cls.find(documents.select_related("creator"), document_id, user)

    @classmethod
    def corpuses_of_parser_output(cls, rows: Iterable[Any], user: Any) -> dict:
        """For rows on a document that name no corpus: one it is in, by row ID.

        Only corpuses that ``user`` may read. Links lead through them.
        """
        documents = {
            row.pk: row.document_id
            for row in rows
            if row.structural and row.corpus_id is None and row.document_id
        }
        paths = (
            readable_paths(user)
            .filter(document_id__in=set(documents.values()))
            .select_related("corpus__creator")
            .order_by("-pk")
        )
        corpuses = {path.document_id: path.corpus for path in paths}
        return {pk: corpuses.get(document) for pk, document in documents.items()}

    @classmethod
    def resolve_structural_document_fallback(
        cls,
        *,
        structural_set_id: int,
        corpus_id: Optional[int],
        user: Any,
    ) -> Any:
        """Best-effort structural-document resolution when no context-scoped
        prefetch (``structural_document_prefetch``) was applied — or its
        user-scoped prefetch resolved to nothing.

        Scopes to the annotation's own corpus, gates by visibility, and
        orders deterministically so this never returns an arbitrary or
        private member of the content-hash-shared ``StructuralAnnotationSet``.
        Query-context scoping (which corpus/document is being viewed) only
        happens via the prefetch in ``structural_document_prefetch``; without
        a corpus to scope against here, any visible member of the shared set
        is an equally "valid" but potentially unrelated-corpus (or the
        standalone import source) pick, so this returns ``None`` rather than
        guessing.

        Args:
            structural_set_id: ``Annotation.structural_set_id`` of the shared set.
            corpus_id: ``Annotation.corpus_id``. Required — without it there is
                no corpus to scope the shared set's documents against.
            user: The requesting user; the result is intersected with
                ``Document.objects.visible_to_user``.

        Returns:
            The corpus-scoped, visible ``Document``, or ``None`` when there is
            no corpus context or no visible member of the set has a path in it.
        """
        from opencontractserver.documents.models import Document

        if not corpus_id:
            return None

        documents = Document.objects.filter(
            is_live("path_records__"),
            structural_annotation_set_id=structural_set_id,
            path_records__corpus_id=corpus_id,
        )
        return cls.filter_visible_qs(documents, user).order_by("slug").first()
