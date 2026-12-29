"""MCP Resource handlers for OpenContracts.

Resources provide static content for context windows, representing specific entities.

Each function takes the corpus part of its URI as ``corpus_address``:
``{creator_slug}/{corpus_slug}``, or the corpus slug alone (see
``CorpusService.get_by_slug``).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from django.contrib.auth.models import AnonymousUser

from opencontractserver.shared.services import BaseService
from opencontractserver.shared.services.authorization.labels import unscreened_labels
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.files import read_field_file_text

if TYPE_CHECKING:
    from opencontractserver.users.types import UserOrAnonymous


def get_corpus_resource(
    corpus_address: str,
    user: UserOrAnonymous | None = None,
) -> str:
    """
    Get corpus resource content.

    URI: corpus://{creator_slug}/{corpus_slug}
    Returns: JSON with corpus metadata and summary statistics
    """
    from opencontractserver.corpuses.services import CorpusService

    user = user or AnonymousUser()
    corpus = CorpusService.get_by_address(user, corpus_address)

    # Get label set info if available
    label_set_data = None
    if corpus.label_set and CorpusService.user_has(
        corpus.label_set, user, PermissionTypes.READ
    ):
        labels = []
        for label in unscreened_labels(user, corpus.label_set)[:20]:  # Limit labels
            labels.append(
                {
                    "text": label.text,
                    "color": label.color or "#000000",
                    "label_type": label.label_type,
                }
            )
        label_set_data = {
            "title": corpus.label_set.title or "",
            "labels": labels,
        }

    return json.dumps(
        {
            "slug": corpus.slug,
            "creator_slug": corpus.creator.slug,
            "title": corpus.title,
            "description": corpus.description or "",
            "document_count": corpus.document_count(),
            "created": corpus.created.isoformat() if corpus.created else None,
            "modified": corpus.modified.isoformat() if corpus.modified else None,
            "label_set": label_set_data,
        }
    )


def get_document_resource(
    corpus_address: str,
    document_slug: str,
    user: UserOrAnonymous | None = None,
) -> str:
    """
    Get document resource content.

    URI: document://{creator_slug}/{corpus_slug}/{document_slug}
    Returns: JSON with document metadata and extracted text

    Note: Document membership is resolved through CorpusDocumentService so
    corpus read access and current DocumentPath state are enforced consistently
    with list_documents.
    """
    from opencontractserver.corpuses.services import (
        CorpusDocumentService,
        CorpusService,
    )

    user = user or AnonymousUser()

    corpus = CorpusService.get_by_address(user, corpus_address)

    # Source of truth for corpus-scoped document lookup; raises
    # ``Document.DoesNotExist`` IDOR-safely when the slug isn't in the
    # corpus or the user lacks corpus READ.
    document = CorpusDocumentService.get_corpus_document_by_slug(
        user=user, corpus=corpus, slug=document_slug
    )

    # Read extracted text
    full_text = ""
    if document.txt_extract_file:
        try:
            # errors="replace" so a few undecodable bytes substitute U+FFFD
            # rather than raising UnicodeDecodeError and silently yielding an
            # empty document to the client.
            full_text = read_field_file_text(
                document.txt_extract_file, errors="replace"
            )
        except Exception:
            full_text = ""

    return json.dumps(
        {
            "slug": document.slug,
            "title": document.title or "",
            "description": document.description or "",
            "file_type": document.file_type or "application/pdf",
            "page_count": document.page_count or 0,
            "text_preview": full_text[:500] if full_text else "",
            "full_text": full_text,
            "created": document.created.isoformat() if document.created else None,
            "corpus": corpus.slug,
            "corpus_creator_slug": corpus.creator.slug,
        }
    )


def get_annotation_resource(
    corpus_address: str,
    document_slug: str,
    annotation_id: int,
    user: UserOrAnonymous | None = None,
) -> str:
    """
    Get annotation resource content.

    URI: annotation://{creator_slug}/{corpus_slug}/{document_slug}/{annotation_id}
    Returns: JSON with annotation details including label and bounding box

    Note: Document membership is resolved through CorpusDocumentService, then
    annotations are filtered through AnnotationService's effective
    permission checks.
    """
    from opencontractserver.annotations.models import Annotation
    from opencontractserver.annotations.services import AnnotationService
    from opencontractserver.corpuses.services import (
        CorpusDocumentService,
        CorpusService,
    )

    user = user or AnonymousUser()

    corpus = CorpusService.get_by_address(user, corpus_address)

    # Source of truth for corpus-scoped document lookup; raises
    # ``Document.DoesNotExist`` IDOR-safely when the slug isn't in the
    # corpus or the user lacks corpus READ.
    document = CorpusDocumentService.get_corpus_document_by_slug(
        user=user, corpus=corpus, slug=document_slug
    )

    # Use query optimizer for efficient permission checking
    annotations = AnnotationService.get_document_annotations(
        document_id=document.id, user=user, corpus_id=corpus.id
    )

    annotation = BaseService.find(annotations, annotation_id, user)
    if annotation is None:
        raise Annotation.DoesNotExist("Annotation matching query does not exist.")

    # Format label data
    label_data = None
    if annotation.annotation_label:
        label_data = {
            "text": annotation.annotation_label.text,
            "color": annotation.annotation_label.color or "#000000",
            "label_type": annotation.annotation_label.label_type,
        }

    return json.dumps(
        {
            "id": str(annotation.id),
            "page": annotation.page,
            "raw_text": annotation.raw_text or "",
            "annotation_label": label_data,
            "json": annotation.json,
            "structural": annotation.structural,
            "created": annotation.created.isoformat() if annotation.created else None,
        }
    )


def get_thread_resource(
    corpus_address: str,
    thread_id: int,
    include_messages: bool = True,
    user: UserOrAnonymous | None = None,
) -> str:
    """
    Get thread resource content.

    URI: thread://{creator_slug}/{corpus_slug}/threads/{thread_id}
    Returns: JSON with thread metadata and optionally messages
    """
    from opencontractserver.conversations.models import (
        ChatMessage,
        Conversation,
        ConversationTypeChoices,
    )
    from opencontractserver.corpuses.services import CorpusService

    from .formatters import format_message_with_replies

    user = user or AnonymousUser()
    corpus = CorpusService.get_by_address(user, corpus_address)

    threads = BaseService.filter_visible(Conversation, user).filter(
        conversation_type=ConversationTypeChoices.THREAD, chat_with_corpus=corpus
    )
    thread = BaseService.find(threads, thread_id, user)

    if not thread:
        raise Conversation.DoesNotExist(
            f"Thread '{thread_id}' not found in corpus '{corpus_address}'"
        )

    data = {
        "id": str(thread.id),
        "title": thread.title or "",
        "description": thread.description or "",
        "is_locked": thread.is_locked,
        "is_pinned": thread.is_pinned,
        "created_at": thread.created.isoformat() if thread.created else None,
    }

    if include_messages:
        # Build hierarchical message structure with prefetch
        messages = list(
            BaseService.filter_visible(ChatMessage, user)
            .filter(conversation=thread, parent_message__isnull=True)
            .prefetch_related("replies__replies")
            .order_by("created_at")
        )
        data["messages"] = [format_message_with_replies(msg, user) for msg in messages]

    return json.dumps(data)
