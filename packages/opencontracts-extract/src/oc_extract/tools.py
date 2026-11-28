"""Agent tools over a :class:`~oc_extract.index.DocumentIndex`.

Every tool is read-only and scoped to the one document being extracted.
Tools that surface annotations record their ids on the run's deps; those
become the record's ``sources`` (the server's ``Datacell.sources``).

Operational failures (e.g. the server's semantic search erroring) come back
to the model as an error payload rather than aborting the run, matching the
server's tool fault-tolerance contract (issue #820).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Iterable
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic_ai import RunContext, Tool

from oc_extract.constants import (
    DEFAULT_OUTLINE_DEPTH,
    DEFAULT_SEARCH_LIMIT,
    DEFAULT_SIMILARITY_TOP_K,
    MAX_ANNOTATION_TEXT_CHARS,
    MAX_SEARCH_LIMIT,
    MAX_SUBTREE_TEXT_CHARS,
    MAX_TEXT_SLICE_CHARS,
    SECTION_PATH_SNIPPET_CHARS,
    TOOL_SNIPPET_CHARS,
)
from oc_extract.index import DocumentIndex
from oc_extract.models import Annotation

logger = logging.getLogger(__name__)

#: ``(query, limit) -> [(annotation_id, similarity)]`` bound to one document.
SemanticSearchFn = Callable[[str, int], Awaitable[list[tuple[str, float]]]]


@dataclass
class ExtractionDeps:
    """Per-run state shared by the tools."""

    index: DocumentIndex
    semantic_search: SemanticSearchFn | None = None
    similarity_top_k: int = DEFAULT_SIMILARITY_TOP_K
    cited_annotation_ids: list[str] = field(default_factory=list)

    def cite(self, annotation_ids: Iterable[str]) -> None:
        """Record citations, de-duplicated, first-seen order."""
        for annotation_id in annotation_ids:
            if annotation_id not in self.cited_annotation_ids:
                self.cited_annotation_ids.append(annotation_id)


def _clip(text: str, limit: int) -> tuple[str, bool]:
    text = text.strip()
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "...", True


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def _summary(
    index: DocumentIndex, annotation: Annotation, score: float | None = None
) -> dict[str, Any]:
    text, truncated = _clip(annotation.raw_text, TOOL_SNIPPET_CHARS)
    summary: dict[str, Any] = {
        "annotation_id": annotation.id,
        "text": text,
        "label": annotation.label,
        "page": annotation.page,
        "structural": annotation.structural,
        "parent_id": annotation.parent_id,
        "child_count": len(index.children(annotation.id)),
    }
    if truncated:
        summary["truncated"] = True
    section_path = [
        _clip(ancestor.raw_text, SECTION_PATH_SNIPPET_CHARS)[0]
        for ancestor in index.ancestors(annotation.id)
    ]
    if section_path:
        summary["section_path"] = section_path
    if score is not None:
        summary["score"] = round(score, 4)
    return summary


def _unknown(annotation_id: str) -> dict[str, str]:
    return {
        "error": f"No annotation with id {annotation_id!r} in this document. "
        "Use ids returned by the search or outline tools."
    }


async def search_annotations(
    ctx: RunContext[ExtractionDeps],
    query: str,
    structural: bool | None = None,
    label: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> list[dict[str, Any]]:
    """Keyword search over the document's annotations, best match first.

    Each hit includes its annotation id, text snippet, label, page, parent id,
    number of children and the headings of the sections it sits in.

    Args:
        query: Words or a phrase to look for.
        structural: True for the document's own structure (sections,
            headings, paragraphs), False for labels people or analyzers
            added, omit for both.
        label: Only annotations whose label contains this text.
        limit: Maximum number of hits to return.
    """
    index = ctx.deps.index
    hits = index.search(
        query,
        structural=structural,
        label=label,
        limit=_clamp(limit, 1, MAX_SEARCH_LIMIT),
    )
    ctx.deps.cite(annotation.id for annotation, _ in hits)
    return [_summary(index, annotation, score) for annotation, score in hits]


async def similarity_search(
    ctx: RunContext[ExtractionDeps], query: str, k: int | None = None
) -> list[dict[str, Any]] | dict[str, str]:
    """Semantic (meaning-based) search over the document's annotations.

    Finds passages that express the idea even when they share no words with
    the query.

    Args:
        query: A natural-language description of what you are looking for.
        k: Maximum number of hits to return.
    """
    deps = ctx.deps
    if deps.semantic_search is None:
        return {"error": "Semantic search is unavailable; use search_annotations."}
    limit = _clamp(k or deps.similarity_top_k, 1, MAX_SEARCH_LIMIT)
    try:
        hits = await deps.semantic_search(query, limit)
    except Exception as exc:  # noqa: BLE001 - surfaced to the model, not raised
        logger.warning("similarity_search failed: %s", exc)
        return {"error": f"similarity_search failed ({exc}); use search_annotations."}
    results = [
        (annotation, score)
        for annotation_id, score in hits
        if (annotation := deps.index.get(annotation_id)) is not None
    ]
    deps.cite(annotation.id for annotation, _ in results)
    return [_summary(deps.index, a, score) for a, score in results]


async def get_document_outline(
    ctx: RunContext[ExtractionDeps], max_depth: int = DEFAULT_OUTLINE_DEPTH
) -> dict[str, Any]:
    """The document's section hierarchy (structural annotations), top down.

    Args:
        max_depth: How many levels below the top-level sections to include.
    """
    index = ctx.deps.index
    nodes = index.outline(max(0, max_depth))
    if not nodes:
        nodes = index.outline(max(0, max_depth), structural_only=False)
    return {
        "document_title": index.document.title,
        "annotation_count": len(index),
        "outline": [
            {
                "depth": depth,
                "annotation_id": annotation.id,
                "text": _clip(annotation.raw_text, SECTION_PATH_SNIPPET_CHARS)[0],
                "label": annotation.label,
                "page": annotation.page,
                "child_count": len(index.children(annotation.id)),
            }
            for depth, annotation in nodes
        ],
    }


async def get_annotation(
    ctx: RunContext[ExtractionDeps], annotation_id: str
) -> dict[str, Any]:
    """One annotation's full text with its place in the hierarchy.

    Returns the annotation, its ancestors (the sections it belongs to, root
    first) and its direct children.

    Args:
        annotation_id: An id returned by another tool.
    """
    index = ctx.deps.index
    annotation = index.get(annotation_id)
    if annotation is None:
        return _unknown(annotation_id)
    ctx.deps.cite([annotation.id])
    text, truncated = _clip(annotation.raw_text, MAX_ANNOTATION_TEXT_CHARS)
    children = index.children(annotation.id)
    result: dict[str, Any] = {
        **_summary(index, annotation),
        "text": text,
        "truncated": truncated,
        "ancestors": [_summary(index, a) for a in index.ancestors(annotation.id)],
        "children": [_summary(index, c) for c in children[:MAX_SEARCH_LIMIT]],
    }
    if len(children) > MAX_SEARCH_LIMIT:
        result["more_children"] = len(children) - MAX_SEARCH_LIMIT
    if annotation.long_description:
        result["long_description"] = annotation.long_description
    return result


async def get_subtree_text(
    ctx: RunContext[ExtractionDeps], annotation_id: str
) -> dict[str, Any]:
    """The text of an annotation together with everything nested under it.

    Use it to read a whole section from its heading.

    Args:
        annotation_id: An id returned by another tool.
    """
    index = ctx.deps.index
    if annotation_id not in index:
        return _unknown(annotation_id)
    ctx.deps.cite([annotation_id])
    text, truncated = index.subtree_text(annotation_id, MAX_SUBTREE_TEXT_CHARS)
    return {"annotation_id": annotation_id, "text": text, "truncated": truncated}


async def list_annotation_labels(ctx: RunContext[ExtractionDeps]) -> dict[str, int]:
    """Every annotation label used in this document, with its count."""
    return dict(ctx.deps.index.label_counts.most_common())


async def load_document_text(
    ctx: RunContext[ExtractionDeps], start: int = 0, end: int | None = None
) -> dict[str, Any]:
    """A slice of the document's plain text.

    Args:
        start: Inclusive start character offset.
        end: Exclusive end offset; defaults to the largest allowed slice.
    """
    text = ctx.deps.index.text
    total = len(text)
    start = _clamp(start, 0, total)
    limit = start + MAX_TEXT_SLICE_CHARS
    end = _clamp(limit if end is None else end, start, min(limit, total))
    return {
        "text": text[start:end],
        "start": start,
        "end": end,
        "total_chars": total,
        "chars_remaining": total - end,
    }


def build_tools(*, semantic_search: bool) -> list[Tool[ExtractionDeps]]:
    """The toolset for one run; ``similarity_search`` only when available."""
    functions: list[Callable[..., Any]] = [
        search_annotations,
        get_document_outline,
        get_annotation,
        get_subtree_text,
        list_annotation_labels,
        load_document_text,
    ]
    if semantic_search:
        functions.insert(0, similarity_search)
    return [Tool(function, takes_ctx=True) for function in functions]
