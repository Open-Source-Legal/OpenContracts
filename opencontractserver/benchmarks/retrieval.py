"""Retrieval probe used by the benchmark runner.

Extraction and retrieval are evaluated on separate axes: extraction uses the
structured-response agent path (which intentionally does not surface raw
citations), retrieval uses the core vector store that powers chat agents.
Keeping the two probes separate gives us clean, interpretable metrics and
lets each dimension fail independently.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass
from typing import Any

from opencontractserver.annotations.models import Annotation
from opencontractserver.llms.vector_stores.core_vector_stores import (
    CoreAnnotationVectorStore,
    SearchMode,
    VectorSearchQuery,
    VectorSearchResult,
)
from opencontractserver.llms.vector_stores.evidence import structural_sources

logger = logging.getLogger(__name__)


Span = tuple[int, int]


@dataclass
class RetrievalResult:
    """Retrieval probe output for a single (query, document) pair.

    Attributes:
        annotation_ids: Primary keys of the annotations returned by the
            vector store, in rank order.
        spans: Parallel list of character spans (pulled from each
            annotation's ``json`` payload, which ``TxtParser`` populates
            with ``{"start": int, "end": int}`` for text documents).
        similarity_scores: Raw similarity scores in rank order.
    """

    annotation_ids: list[int]
    spans: list[Span]
    similarity_scores: list[float]
    # Parallel list of document IDs — needed when ``corpus_wide=True`` so
    # the metric layer can filter intersection to the target document
    # (matching LegalBench-RAG's ``snippet.file_path == gt_snippet.file_path``
    # check in ``run_benchmark.py:29``).  In per-document mode every entry
    # equals the queried document_id, and scoring collapses to the
    # single-doc formulas unchanged.
    document_ids: list[int | None] = dataclasses.field(default_factory=list)


def probe_retrieval(
    *,
    corpus_id: int,
    document_id: int,
    query_text: str,
    top_k: int,
    user_id: int | None = None,
    corpus_wide: bool = False,
    search_mode: SearchMode = "hybrid",
    character_budget: int | None = None,
    disable_reranking: bool = False,
) -> RetrievalResult:
    """Retrieve the top-k annotations for ``query_text`` via the core vector store.

    By default, only annotations belonging to ``document_id`` inside
    ``corpus_id`` are considered — this matches OpenContracts' production
    extraction protocol (one agent run per target document).

    With ``corpus_wide=True`` the document filter is dropped and the probe
    searches the entire ``corpus_id``.  This matches LegalBench-RAG's
    baseline, which has no document filter and forces the retriever to
    find the right file plus the right span in a single shot.  Use this
    mode when you want numbers directly comparable to the paper.

    Args:
        corpus_id: The corpus the benchmark loader created.
        document_id: The document to search within (ignored when
            ``corpus_wide=True``; kept on the signature so callers don't
            need to branch on mode).
        query_text: The benchmark query.
        top_k: Number of top annotations to return.
        user_id: Optional user id to thread through for ACL filtering.
            When omitted, only public/structural annotations are visible.
        corpus_wide: If ``True``, do not filter by ``document_id``.
        search_mode: First-stage retrieval method.
        character_budget: Optional total ranked passage characters to score.
        disable_reranking: Bypass the site default for a first-stage baseline.

    Returns:
        A :class:`RetrievalResult` ready for the metrics module.
    """
    if character_budget is not None and character_budget < 1:
        raise ValueError("character_budget must be positive")
    store = CoreAnnotationVectorStore(
        corpus_id=corpus_id,
        document_id=None if corpus_wide else document_id,
        user_id=user_id,
        use_default_reranker=not disable_reranking,
    )
    query = VectorSearchQuery(
        query_text=query_text, similarity_top_k=top_k, mode=search_mode
    )
    results: list[VectorSearchResult] = store.search(query)

    annotation_ids: list[int] = []
    spans: list[Span] = []
    scores: list[float] = []
    doc_ids: list[int | None] = []
    sources = structural_sources(store, results)
    remaining = character_budget

    for hit in results:
        annotation: Annotation = hit.annotation
        span = _annotation_char_span(annotation)
        if span is None:
            # Non-text or malformed payload — skip but keep going.
            logger.debug(
                "Skipping annotation %s (no text span available)", annotation.id
            )
            continue
        # Charge repeated text and off-target documents too. The last span
        # is clipped at the same half-open character boundary as the scorer.
        if remaining is not None:
            if remaining <= 0:
                break
            start, end = span
            span = (start, min(start + remaining, end))
            remaining -= span[1] - start
        annotation_ids.append(annotation.id)
        spans.append(span)
        scores.append(float(hit.similarity_score))
        source = (
            sources.get(annotation.structural_set_id)
            if annotation.structural_set_id
            else None
        )
        doc_ids.append(
            annotation.document_id or (source.document_id if source else None)
        )

    return RetrievalResult(
        annotation_ids=annotation_ids,
        spans=spans,
        similarity_scores=scores,
        document_ids=doc_ids,
    )


def _annotation_char_span(annotation: Annotation) -> Span | None:
    """Pull a ``(start, end)`` char span from an annotation's JSON payload.

    Benchmark documents are always text/plain, so their annotations store
    ``{"start": int, "end": int}`` via ``TxtParser``.  Non-text annotations
    (multipage PDFs, PAWLs, etc.) are skipped — they're meaningless for
    LegalBench-RAG character-offset metrics.
    """
    payload: Any = annotation.json
    if not isinstance(payload, dict):
        return None
    start = payload.get("start")
    end = payload.get("end")
    if not isinstance(start, int) or not isinstance(end, int):
        return None
    if start < 0 or end <= start:
        return None
    return start, end
