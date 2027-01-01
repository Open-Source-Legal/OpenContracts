"""Persist Tabula Razer groundings as PDF token or text span annotations."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from oc_extract.models import GroundedSpan

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from opencontractserver.annotations.models import Annotation, AnnotationLabel
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.extracts.models import Datacell

logger = logging.getLogger(__name__)


def persist_grounded_spans(
    cell: Datacell,
    corpus: Corpus,
    alignment_results: Sequence[GroundedSpan],
    annotation_type: str,
) -> list[Annotation]:
    """Create Annotation objects for each alignment result.

    For PDFs, saves the token location (bounding boxes) Tabula Razer
    reports with each span. For text/DOCX, creates span annotations with
    character offsets.

    Annotation creation is idempotent: re-running grounding (e.g. after a
    Celery retry) reuses existing OC_EXTRACT_SOURCE annotations with the
    same span coordinates rather than creating duplicates.

    The label/labelset lookup is performed inside the per-annotation
    savepoint so that a transient failure (e.g. a labelset constraint
    violation) only loses the affected annotation instead of aborting the
    whole batch.

    Returns list of saved Annotation instances (may include both newly
    created and previously existing rows on retry).
    """
    from django.db import transaction

    from opencontractserver.annotations.models import (
        SPAN_LABEL,
        TOKEN_LABEL,
    )
    from opencontractserver.constants.annotations import OC_EXTRACT_SOURCE_LABEL

    if not alignment_results:
        return []

    annotations: list[Annotation] = []

    # Cache the label across iterations so the happy path is one DB lookup,
    # not N. Reset on ANY savepoint rollback (not just label-lookup failures):
    # if the label/labelset was created inside this iteration's savepoint and
    # then rolled back due to a downstream failure, the cached reference is
    # stale. ensure_label_and_labelset is idempotent, so the cost of an
    # unnecessary re-fetch after, e.g., a page=None ValueError is one SELECT.
    cached_label: AnnotationLabel | None = None

    for result in alignment_results:
        try:
            with transaction.atomic():
                if cached_label is None:
                    cached_label = corpus.ensure_label_and_labelset(
                        label_text=OC_EXTRACT_SOURCE_LABEL,
                        creator_id=cell.creator_id,
                        label_type=annotation_type,
                    )
                label_obj = cached_label

                if annotation_type == TOKEN_LABEL:
                    annot = _create_pdf_annotation(result, cell, corpus, label_obj)
                elif annotation_type == SPAN_LABEL:
                    annot = _create_span_annotation(result, cell, corpus, label_obj)
                else:
                    continue

                annotations.append(annot)

        except Exception:
            cached_label = None
            logger.warning(
                "Failed to create grounding annotation for %r "
                "at [%d:%d] in document %d",
                result.query_text[:50],
                result.char_start,
                result.char_end,
                cell.document_id,
                exc_info=True,
            )

    # Deduplicate by primary key, preserving first-seen order.
    #
    # Why this is needed (not a bug masked): ``align_text_to_document``
    # returns at most one ``AlignmentResult`` per query string, but
    # multiple distinct extraction values can legitimately resolve to the
    # same source span — e.g. a column extracted as both
    # ``["Acme Holdings", "Acme Holdings Inc."]`` where each substring
    # gets its own alignment but both anchor on the same token range, or
    # an idempotent re-run where ``get_or_create`` returns the existing
    # row twice for the same phrase.  In both cases the underlying
    # source annotation is the same row, and returning duplicates would
    # make ``len(annotations)`` diverge from ``datacell.sources.count()``
    # (since ``M2M.add()`` is itself idempotent) and break the idempotency
    # invariants that downstream consumers — including the idempotency
    # tests in ``test_extraction_grounding.py`` — rely on.
    seen_pks: set[int] = set()
    deduped: list[Annotation] = []
    for annot in annotations:
        if annot.pk in seen_pks:
            continue
        seen_pks.add(annot.pk)
        deduped.append(annot)
    cell.sources.add(*deduped)
    return deduped


# Reverse relations a grounding row owns: they go with it, so they do not
# keep it alive. Any other reference (a chat or research citation, a note, a
# relationship endpoint, a reference edge, a cell) means someone relies on it.
# The grants exist only for ``annotations.0107``, which passes a model from before
# ``annotations.0113`` dropped their tables.
_GROUNDING_ROW_OWNED_RELATIONS = frozenset(
    {
        "annotationgroupobjectpermission",
        "annotationuserobjectpermission",
        "embedding_set",
    }
)


def without_references(annotations: QuerySet, *ignored: str) -> QuerySet:
    """``annotations`` that nothing refers to, apart from what a row owns.

    ``ignored`` names further relations to leave out. This reads the model of
    the queryset, so migrations can pass a historical one.
    """
    names = (
        (relation.get_accessor_name(), relation.field.related_query_name())
        for relation in annotations.model._meta.related_objects
    )
    return annotations.filter(
        **{
            f"{query_name}__isnull": True
            for accessor, query_name in names
            if _GROUNDING_ROW_OWNED_RELATIONS.isdisjoint((accessor, query_name))
            and query_name not in ignored
        }
    )


def discard_unreferenced_grounding(annotation_ids: Sequence[int]) -> int:
    """Delete grounding rows in ``annotation_ids`` that nothing references.

    A retry unlinks its previous grounding rows; ``persist_grounded_spans``
    shares rows across cells, and chat, research, notes or relationships may
    cite them too. Only rows with no reference outside
    ``_GROUNDING_ROW_OWNED_RELATIONS`` are deleted, so a relation added later
    keeps rows alive by default. Returns the number of rows deleted.
    """
    from opencontractserver.annotations.models import Annotation

    if not annotation_ids:
        return 0
    rows = without_references(
        Annotation.objects.filter(pk__in=annotation_ids, is_grounding_source=True)
    )
    deleted = Annotation.objects.filter(pk__in=list(rows.values_list("pk", flat=True)))
    return deleted.delete()[1].get(Annotation._meta.label, 0)


def _create_pdf_annotation(
    result: GroundedSpan,
    cell: Datacell,
    corpus: Corpus,
    label_obj: AnnotationLabel,
) -> Annotation:
    """Create (or fetch) a TOKEN_LABEL annotation for a PDF document.

    Tabula Razer projects the span through the document's PAWLS layer as
    PlasmaPDF does, except that earlier pages of a multi-page span get the
    capped last-page margin. ``raw_text`` is the span's text, as PlasmaPDF's
    top-level ``rawText`` was.

    Idempotent: returns the existing annotation if one with the same
    document, label, page, and raw text already exists.

    Raises ``ValueError`` inside the savepoint when the span has no token
    location (e.g. it covers no token); the caller's per-annotation
    ``try/except`` rolls back the savepoint and logs the skip.
    """
    from opencontractserver.annotations.models import TOKEN_LABEL, Annotation

    if result.annotation_type != TOKEN_LABEL or result.page is None:
        raise ValueError(
            f"No token location for span [{result.char_start}:{result.char_end}]."
        )

    # Note: ``json`` (bounding boxes) is in ``defaults``, NOT a lookup key.
    # For PDFs the (document, corpus, label, page, raw_text) tuple already
    # uniquely identifies the span; the bounding-box layout is
    # deterministic for stable input, so on Celery retry we want to reuse
    # the existing annotation rather than create a near-duplicate that
    # differs only by bounding-box reformatting. Span annotations key on
    # ``json`` because the char offsets ARE the identity for a text/DOCX
    # document.
    #
    # ``corpus`` IS in the lookup so a multi-corpus document doesn't share
    # a single annotation between unrelated corpora — datacell.sources
    # must point to an annotation whose ``corpus`` matches the extract's
    # corpus, otherwise ``MIN(document_permission, corpus_permission)``
    # falls back to the wrong corpus's permissions.
    #
    # ``created_by_extract`` IS in the lookup because evidence has the audience
    # of the extract it supports, so two extracts never share a row.
    #
    # ``creator`` is in the lookup AND in the backing partial UniqueConstraint
    # ``annotation_unique_token_label_evidence_key`` (see Annotation.Meta).
    # The constraint promotes idempotency from a best-effort
    # ``get_or_create`` to a correctness invariant: if two Celery workers
    # race on the same datacell, the loser's CREATE raises IntegrityError
    # and ``get_or_create`` falls back to a SELECT.
    # ``structural=False`` is in the lookup (not just defaults) so the
    # constraint condition (which includes structural=False) and the
    # get_or_create lookup are symmetric — if a stray structural row ever
    # shared the rest of the key tuple, get_or_create wouldn't silently
    # return it and bypass the constraint.
    annot, _ = Annotation.objects.get_or_create(
        document_id=cell.document_id,
        corpus=corpus,
        created_by_extract_id=cell.extract_id,
        annotation_label=label_obj,
        page=result.page,
        annotation_type=TOKEN_LABEL,
        raw_text=result.matched_text,
        creator_id=cell.creator_id,
        is_grounding_source=True,
        structural=False,
        defaults={
            "json": result.annotation_json,
        },
    )
    return annot


def _create_span_annotation(
    result: GroundedSpan,
    cell: Datacell,
    corpus: Corpus,
    label_obj: AnnotationLabel,
) -> Annotation:
    """Create (or fetch) a SPAN_LABEL annotation for a text/DOCX document.

    Idempotent: returns the existing annotation if one with the same
    document, label, and span coordinates already exists.

    Note: ``page`` is hardcoded to ``1`` because plain-text and DOCX
    documents don't carry a page-break map through the txt_extract_file
    pipeline, so we cannot derive an accurate page from the character
    offset.  For DOCX in particular this is a known limitation; the field
    serves as a placeholder and the actual location is encoded by the
    character offsets in ``json``.

    Identity key uses ``json={"start": ..., "end": ...}``.

    .. important::
       The ``json`` lookup is **PostgreSQL-specific**.  Django maps
       ``JSONField`` to PostgreSQL ``jsonb`` (structural equality —
       ``{"start": 1, "end": 2}`` matches ``{"end": 2, "start": 1}``)
       but to plain ``TEXT`` on SQLite, where comparison is lexical.
       A future contributor running this pipeline on SQLite would see
       silent ``get_or_create`` misses on dict-key reordering.  The
       project's runtime and test database are both PostgreSQL, so
       this is documented rather than guarded.  We still construct
       the dict in a stable insertion order to keep behaviour
       predictable across backends.

    ``corpus`` IS in the lookup so a multi-corpus document doesn't share
    a single annotation between unrelated corpora — see the parallel
    docstring on ``_create_pdf_annotation`` for the permission rationale.

    ``created_by_extract`` and ``creator`` are in the lookup AND in the
    backing partial UniqueConstraint ``annotation_unique_span_label_evidence_key`` so
    racing Celery retries collapse to a single row.
    """
    from opencontractserver.annotations.models import SPAN_LABEL, Annotation

    # See sibling note in ``_create_pdf_annotation``: ``structural=False`` is
    # in the lookup so the constraint condition and get_or_create lookup
    # cover the exact same row population.
    annot, _ = Annotation.objects.get_or_create(
        document_id=cell.document_id,
        corpus=corpus,
        created_by_extract_id=cell.extract_id,
        annotation_label=label_obj,
        annotation_type=SPAN_LABEL,
        raw_text=result.matched_text,
        json={"start": result.char_start, "end": result.char_end},
        creator_id=cell.creator_id,
        is_grounding_source=True,
        structural=False,
        defaults={
            "page": 1,
        },
    )
    return annot
