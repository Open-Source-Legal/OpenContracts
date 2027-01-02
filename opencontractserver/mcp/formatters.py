"""Response formatters for MCP resources and tools."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from opencontractserver.annotations.models import Annotation, Relationship
    from opencontractserver.conversations.models import ChatMessage, Conversation
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document
    from opencontractserver.llms.vector_stores.core_relationship_vector_store import (
        RelationshipVectorSearchResult,
    )


# The columns of a document that make a ``DocumentName``, in its order.
DOCUMENT_NAME_COLUMNS = ("slug", "title", "creator__slug")


class DocumentName(NamedTuple):
    """What a search hit says about the document it is in."""

    slug: str | None = None
    title: str | None = None
    creator_slug: str | None = None

    def as_fields(self) -> dict:
        return {
            "document_slug": self.slug,
            # Needed to name the document when others in the corpus share the slug.
            "document_creator_slug": self.creator_slug,
            "document_title": self.title or "",
        }


def _truncate(text: str, max_chars: int) -> str:
    """Bound a string for AI-facing payloads, marking elision."""
    text = text or ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + " …[truncated]"


def _dedupe_search_hits(hits: list[dict]) -> list[dict]:
    """Collapse search hits that resolve to the same annotation or block.

    Passages are keyed by ``annotation_id`` — the annotation->embedding join
    can return one row per stored vector, so the same annotation otherwise
    appears multiple times with an identical score, wasting the caller's
    ``limit`` budget. Blocks are keyed by ``relationship_id`` rather than
    their truncated previews, which can be identical for distinct blocks.
    The first occurrence wins, so callers should de-duplicate *after*
    sorting by score to keep the highest-scoring
    instance. Hits missing an identity fall back to a per-position key so a
    ``None`` id never collapses distinct hits into one.
    """
    seen: set = set()
    deduped: list[dict] = []
    for index, hit in enumerate(hits):
        key: tuple
        if hit.get("type") == "passage":
            annotation_id = hit.get("annotation_id")
            key = ("passage", annotation_id) if annotation_id else ("passage", index)
        else:
            relationship_id = hit.get("relationship_id")
            key = ("block", relationship_id) if relationship_id else ("block", index)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(hit)
    return deduped


def format_corpus_summary(corpus: Corpus) -> dict:
    """Format a corpus for list display."""
    return {
        "slug": corpus.slug,
        # A corpus slug is unique per creator only; it takes both to name one.
        "creator_slug": corpus.creator.slug,
        "title": corpus.title,
        "description": corpus.description or "",
        "document_count": (
            corpus.document_count() if hasattr(corpus, "document_count") else 0
        ),
        "created": corpus.created.isoformat() if corpus.created else None,
    }


def format_document_summary(document: Document) -> dict:
    """Format a document for list display."""
    return {
        "slug": document.slug,
        # A document slug is unique per creator only; it takes both to name one. The
        # key is that of the argument, because ``creator_slug`` means the corpus there.
        "document_creator_slug": document.creator.slug,
        "title": document.title or "",
        "description": document.description or "",
        "page_count": document.page_count or 0,
        "file_type": document.file_type or "unknown",
        "created": document.created.isoformat() if document.created else None,
    }


def format_annotation(annotation: Annotation) -> dict:
    """Format an annotation for API response (lean, AI-facing shape).

    Drops ``color`` and ``created`` (low signal, high token cost for an AI
    consumer). The ``structural`` flag is retained so callers can always
    delineate layout-derived chunks from human/analysis annotations.
    """
    label_data = None
    if annotation.annotation_label:
        label_data = {
            "text": annotation.annotation_label.text,
            "label_type": annotation.annotation_label.label_type,
        }

    return {
        "id": str(annotation.id),
        "page": annotation.page,
        "raw_text": annotation.raw_text or "",
        "annotation_label": label_data,
        "structural": annotation.structural,
    }


def format_search_passage(
    annotation: Annotation,
    similarity_score: float | None = None,
    struct_doc_lookup: Mapping[int, tuple[str | None, ...]] | None = None,
) -> dict:
    """Format an annotation as a passage-level search hit.

    Document-attached annotations resolve their document via the ``document``
    FK. Structural annotations carry ``document_id=NULL`` and reach their
    document only through ``structural_set`` (mirrored by the document's
    ``structural_annotation_set``); for those, callers must pass a
    ``struct_doc_lookup`` mapping ``structural_set_id -> DocumentName``.
    The lookup is supplied (rather than resolved lazily) because a structural
    set can be shared across documents/corpuses, so the slug must be picked
    within the caller's corpus scope — an unscoped lookup could mislabel the
    hit with a document from another corpus. Without the lookup a structural
    hit reports ``document_slug=None`` (prior behaviour, preserved).
    """
    from opencontractserver.constants.mcp import MCP_SEARCH_SNIPPET_MAX_CHARS

    structural_set_id: int | None = getattr(annotation, "structural_set_id", None)
    name = DocumentName()
    if annotation.document_id:
        doc = annotation.document
        if doc:
            name = DocumentName(doc.slug, doc.title, doc.creator.slug)
    elif struct_doc_lookup and structural_set_id is not None:
        name = DocumentName(*struct_doc_lookup.get(structural_set_id, name))

    return {
        "type": "passage",
        # ``annotation_id`` bridges a search hit back to the underlying
        # annotation: callers can read it via the ``annotation://`` resource or
        # cross-reference ``list_annotations``. It is also the stable identity
        # ``search_corpus`` dedupes on (the annotation→embedding join can
        # surface the same annotation once per stored vector). Matches the
        # ``annotation_id`` key used by ``format_relationship`` nodes.
        "annotation_id": str(annotation.id),
        **name.as_fields(),
        "page": annotation.page,
        "text": _truncate(annotation.raw_text or "", MCP_SEARCH_SNIPPET_MAX_CHARS),
        "structural": annotation.structural,
        "similarity_score": (
            float(similarity_score) if similarity_score is not None else None
        ),
    }


def format_search_block(
    result: RelationshipVectorSearchResult,
    doc_lookup: Mapping[int, tuple[str | None, ...]] | None = None,
) -> dict:
    """Format a ``RelationshipVectorSearchResult`` as a block-level search hit.

    ``result`` already carries ``block_text``, ``label_text``, ``document_id``
    and member ids, so only a light lookup of the document's name is needed.
    Expose the relationship id for stable deduplication of truncated previews.

    Callers formatting many blocks (e.g. ``search_corpus``) should pass a
    pre-fetched ``doc_lookup`` mapping ``document_id -> DocumentName`` to avoid
    a per-block ``Document`` query (N+1). When omitted, the name is looked up
    lazily so single-block callers stay correct.
    """
    from opencontractserver.constants.mcp import MCP_BLOCK_SNIPPET_MAX_CHARS

    name = DocumentName()
    if result.document_id:
        if doc_lookup is not None:
            name = DocumentName(*doc_lookup.get(result.document_id, name))
        else:
            from opencontractserver.documents.models import Document

            found = (
                Document.objects.filter(pk=result.document_id)
                .values_list(*DOCUMENT_NAME_COLUMNS)
                .first()
            )
            name = DocumentName(*(found or name))

    member_count = (1 if result.source_annotation_id else 0) + len(
        result.target_annotation_ids
    )
    return {
        "type": "block",
        "relationship_id": (
            str(result.relationship.pk) if result.relationship is not None else None
        ),
        **name.as_fields(),
        "page": None,
        "label": result.label_text,
        "text": _truncate(result.block_text or "", MCP_BLOCK_SNIPPET_MAX_CHARS),
        "member_count": member_count,
        "similarity_score": float(result.similarity_score),
    }


def format_relationship(rel: Relationship) -> dict:
    """Format a ``Relationship`` as labeled source->target edges."""
    from opencontractserver.constants.mcp import MCP_REL_ANNOTATION_TEXT_MAX_CHARS

    def _node(a: Annotation) -> dict:
        return {
            "annotation_id": str(a.id),
            "page": a.page,
            "text": _truncate(a.raw_text or "", MCP_REL_ANNOTATION_TEXT_MAX_CHARS),
        }

    label = rel.relationship_label if rel.relationship_label_id else None
    return {
        "id": str(rel.id),
        "label": label.text if label else None,
        "structural": rel.structural,
        "source": [_node(a) for a in rel.source_annotations.all()],
        "target": [_node(a) for a in rel.target_annotations.all()],
    }


def format_thread_summary(thread: Conversation) -> dict:
    """Format a thread for list display."""
    return {
        "id": str(thread.id),
        "title": thread.title or "",
        "description": thread.description or "",
        "message_count": getattr(thread, "message_count", 0),
        "is_pinned": thread.is_pinned,
        "is_locked": thread.is_locked,
        "created_at": thread.created.isoformat() if thread.created else None,
        "last_activity": thread.modified.isoformat() if thread.modified else None,
    }


def format_message(message: ChatMessage) -> dict:
    """Format a single message without replies."""
    return {
        "id": str(message.id),
        "content": message.content,
        "msg_type": message.msg_type,
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "upvote_count": message.upvote_count,
        "downvote_count": message.downvote_count,
    }


def format_message_tree(messages: Iterable[ChatMessage]) -> list[dict]:
    """Format the messages of a thread with their replies below them.

    ``messages`` are all that the caller can read there, in the order to show them. A
    reply to one that is not among them stands at the top, as in the app.
    """
    messages = list(messages)
    readable = {message.pk for message in messages}
    replies: defaultdict[int | None, list[ChatMessage]] = defaultdict(list)
    for message in messages:
        parent = message.parent_message_id
        replies[parent if parent in readable else None].append(message)
    return [format_message_with_replies(message, replies) for message in replies[None]]


def format_message_with_replies(
    message: ChatMessage,
    replies: Mapping[int | None, list[ChatMessage]],
    max_depth: int = 3,
    current_depth: int = 0,
) -> dict:
    """
    Format a message with its replies recursively.

    ``replies`` holds the replies to each message, by its ID.
    Limits recursion depth to prevent deeply nested structures.
    """
    formatted = format_message(message)
    below = replies.get(message.pk, [])

    if current_depth >= max_depth:
        formatted["replies"] = []
        formatted["has_more_replies"] = bool(below)
        return formatted

    formatted["replies"] = [
        format_message_with_replies(reply, replies, max_depth, current_depth + 1)
        for reply in below
    ]

    return formatted
