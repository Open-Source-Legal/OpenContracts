"""
Moderation tools for thread and message management.

These tools allow agents to:
1. Read thread/message context for moderation decisions
2. Take moderation actions (lock/pin/delete with proper audit logging)
3. Post agent messages to threads

People are named by their public handle (``User.public_handle``) under the
``*_username`` keys. Login names are private.

All moderation actions use existing model methods which handle:
- Permission checking (can_moderate)
- Audit logging (ModerationAction creation)
- Proper state management

## Permission Model for Automated Actions

`moderator_id` is an actor-identity parameter (`TOOL_ACTOR_IDENTITY_PARAMS` in
`constants/tools.py`): the agent factory binds it to the factory's `user_id`
and hides it from the LLM, so neither the model nor a caller-supplied argument
can substitute another moderator. `_check_target_permissions`
(`pydantic_ai_tools.py`) asks `can_moderate()` before a tool runs, and the model
methods ask again. It grants access to:
- Superusers
- Thread creator
- Corpus owner
- Designated corpus moderators with the specific power for that action

For automated actions triggered by corpus actions, the corpus owner (who
configured the action) inherently has moderation rights, so passing their
user ID as moderator_id will always succeed. For an agent acting for anyone else a call
fails with PermissionError, the same for a hidden thread as for one that does not exist.
The functions here make the same distinction for themselves (``_to_moderate``).
"""

from __future__ import annotations

import logging
from typing import Any

from asgiref.sync import sync_to_async

from opencontractserver.shared.services.authorization import refused
from opencontractserver.shared.services.authorization.discussions import changed_by
from opencontractserver.shared.services.base import BaseService
from opencontractserver.types.enums import PermissionTypes

from .core_tools._helpers import get_user_or_none

logger = logging.getLogger(__name__)


# Default limit for thread messages retrieval
DEFAULT_THREAD_MESSAGE_LIMIT = 20


# --------------------------------------------------------------------------- #
# Context Retrieval Tools (Read-only, no approval needed)
# --------------------------------------------------------------------------- #


def get_thread_context(thread_id: int, user_id: int | None = None) -> dict[str, Any]:
    """
    Get thread metadata and status.

    Args:
        thread_id: Primary key of the Conversation (thread)
        user_id: Whom the answer is for, who must be able to read the thread. A
            corpus or document that they cannot read is not named. ``None`` is an
            anonymous visitor.

    Returns:
        Dictionary with thread metadata including title, creator, lock/pin status.
        ``message_count`` counts the messages that they can read.
    """
    from opencontractserver.conversations.models import Conversation
    from opencontractserver.conversations.services import ConversationService
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    user = get_user_or_none(user_id)
    thread = BaseService.get_or_none(Conversation, thread_id, user)
    if thread is None:
        raise ValueError(f"Thread with id={thread_id} does not exist.")
    corpus = BaseService.get_or_none(
        Corpus, thread.chat_with_corpus_id, user, attempt=False
    )
    document = BaseService.get_or_none(
        Document, thread.chat_with_document_id, user, attempt=False
    )

    return {
        "id": thread.id,
        "title": thread.title,
        "description": thread.description or "",
        "creator_id": thread.creator_id,
        "creator_username": thread.creator.public_handle if thread.creator else None,
        "created_at": thread.created_at.isoformat(),
        "is_locked": thread.is_locked,
        "locked_at": thread.locked_at.isoformat() if thread.locked_at else None,
        "locked_by_username": (
            thread.locked_by.public_handle if thread.locked_by else None
        ),
        "is_pinned": thread.is_pinned,
        "pinned_at": thread.pinned_at.isoformat() if thread.pinned_at else None,
        "pinned_by_username": (
            thread.pinned_by.public_handle if thread.pinned_by else None
        ),
        "corpus_id": corpus.pk if corpus else None,
        "corpus_title": corpus.title if corpus else None,
        "document_id": document.pk if document else None,
        "document_title": document.title if document else None,
        "message_count": ConversationService.get_messages(user, thread).count(),
        "is_deleted": thread.deleted_at is not None,
    }


async def aget_thread_context(
    thread_id: int, user_id: int | None = None
) -> dict[str, Any]:
    """Async version of get_thread_context."""
    return await sync_to_async(get_thread_context, thread_sensitive=False)(
        thread_id, user_id
    )


def get_thread_messages(
    thread_id: int,
    user_id: int | None = None,
    limit: int = DEFAULT_THREAD_MESSAGE_LIMIT,
) -> list[dict[str, Any]]:
    """
    Retrieve recent messages from a thread.

    Args:
        thread_id: Primary key of the Conversation (thread)
        user_id: Whom the answer is for, who must be able to read the thread. They
            get the messages that they can read, and nobody reads a deleted one.
            ``None`` is an anonymous visitor.
        limit: Maximum messages to return (most recent first)

    Returns:
        List of message dictionaries with content, author, timestamps, votes
    """
    from opencontractserver.conversations.models import Conversation
    from opencontractserver.conversations.services import ConversationService

    user = get_user_or_none(user_id)
    thread = BaseService.get_or_none(Conversation, thread_id, user)
    if thread is None:
        raise ValueError(f"Thread with id={thread_id} does not exist.")

    messages_qs = (
        ConversationService.get_messages(user, thread)
        .select_related("creator")
        .order_by("-created_at")[:limit]
    )

    return [
        {
            "id": msg.id,
            "content": msg.content,
            "msg_type": msg.msg_type,
            "creator_id": msg.creator_id,
            "creator_username": msg.creator.public_handle if msg.creator else None,
            "created_at": msg.created_at.isoformat(),
            "is_deleted": msg.deleted_at is not None,
            "upvote_count": msg.upvote_count,
            "downvote_count": msg.downvote_count,
            "parent_message_id": msg.parent_message_id,
        }
        for msg in messages_qs
    ]


async def aget_thread_messages(
    thread_id: int,
    user_id: int | None = None,
    limit: int = DEFAULT_THREAD_MESSAGE_LIMIT,
) -> list[dict[str, Any]]:
    """Async version of get_thread_messages."""
    return await sync_to_async(get_thread_messages, thread_sensitive=False)(
        thread_id, user_id, limit
    )


def get_message_content(message_id: int, user_id: int | None = None) -> dict[str, Any]:
    """
    Get full content and metadata for a specific message.

    Args:
        message_id: Primary key of the ChatMessage
        user_id: Whom the answer is for, who must be able to read the message. The
            thread is named only if they can read that too, which the author of a
            message may no longer do. Only replies that they can read are counted.
            ``None`` is an anonymous visitor.

    Returns:
        Dictionary with full message content and metadata
    """
    from opencontractserver.conversations.models import ChatMessage, Conversation

    user = get_user_or_none(user_id)
    msg = BaseService.get_or_none(ChatMessage, message_id, user)
    if msg is None:
        raise ValueError(f"Message with id={message_id} does not exist.")
    thread = BaseService.get_or_none(
        Conversation, msg.conversation_id, user, attempt=False
    )
    replies = BaseService.filter_visible(ChatMessage, user).filter(parent_message=msg)

    return {
        "id": msg.id,
        "content": msg.content,
        "msg_type": msg.msg_type,
        "creator_id": msg.creator_id,
        "creator_username": msg.creator.public_handle if msg.creator else None,
        "thread_id": thread.pk if thread else None,
        "thread_title": thread.title if thread else None,
        "created_at": msg.created_at.isoformat(),
        "is_deleted": msg.deleted_at is not None,
        "deleted_at": msg.deleted_at.isoformat() if msg.deleted_at else None,
        "upvote_count": msg.upvote_count,
        "downvote_count": msg.downvote_count,
        "parent_message_id": msg.parent_message_id,
        "reply_count": replies.count(),
    }


async def aget_message_content(
    message_id: int, user_id: int | None = None
) -> dict[str, Any]:
    """Async version of get_message_content."""
    return await sync_to_async(get_message_content, thread_sensitive=False)(
        message_id, user_id
    )


# --------------------------------------------------------------------------- #
# Moderation Action Tools (require approval when not pre-authorized)
# --------------------------------------------------------------------------- #


def _moderator(moderator_id: int) -> Any:
    from django.contrib.auth import get_user_model

    moderator = get_user_model().objects.filter(pk=moderator_id).first()
    if moderator is None:
        raise ValueError(f"User with id={moderator_id} does not exist.")
    return moderator


def _to_moderate(model: Any, pk: int, action: str, moderator_id: int) -> tuple:
    """The thread or message with this ID, and the account that is to moderate it.

    Whoever can neither moderate nor read it is told that it does not exist, and a
    reader that they may not. Only a moderator learns what state it is in.
    """
    row = model.objects.filter(pk=pk).first()
    moderator = _moderator(moderator_id)
    thread = getattr(row, "conversation", row)
    message = None if row is thread else row
    if thread is not None:
        if thread.can_moderate(moderator, action, message):
            return row, moderator
        refused(moderator, row, changed_by(action))
    if row is None or not BaseService.user_has(row, moderator, PermissionTypes.READ):
        kind = "Message" if model.__name__ == "ChatMessage" else "Thread"
        raise ValueError(f"{kind} with id={pk} does not exist.")
    raise PermissionError("Only a moderator of the thread can do this")


# The field an action sets, to what, and how it is reported.
_THREAD_ACTIONS = {
    "lock": ("is_locked", True, "locked"),
    "unlock": ("is_locked", False, "unlocked"),
    "pin": ("is_pinned", True, "pinned"),
    "unpin": ("is_pinned", False, "unpinned"),
}


def _moderate_thread(
    action: str, thread_id: int, reason: str, moderator_id: int
) -> dict[str, Any]:
    from opencontractserver.conversations.models import Conversation

    field, value, done = _THREAD_ACTIONS[action]
    thread, moderator = _to_moderate(Conversation, thread_id, action, moderator_id)
    if getattr(thread, field) == value:
        state = f"already {done}" if value else f"not {done.removeprefix('un')}"
        return {
            "success": False,
            "thread_id": thread_id,
            "action": action,
            "message": f"Thread is {state}",
        }
    getattr(thread, action)(moderator=moderator, reason=reason)
    logger.info(f"Thread {thread_id} {done} by agent (moderator: {moderator.username})")
    return {
        "success": True,
        "thread_id": thread_id,
        "action": done,
        "reason": reason,
    }


def delete_message(
    message_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """
    Soft delete a message.

    Uses existing model method for proper audit logging via ModerationAction.

    Args:
        message_id: ID of the message to delete
        reason: Reason for deletion (stored in ModerationAction)
        moderator_id: User ID of the moderator (agent's creator)

    Returns:
        Success status and details
    """
    from opencontractserver.conversations.models import ChatMessage

    msg, moderator = _to_moderate(
        ChatMessage, message_id, "soft_delete_message", moderator_id
    )
    msg.soft_delete_message(moderator=moderator, reason=reason)

    logger.info(
        f"Message {message_id} deleted by agent (moderator: {moderator.username})"
    )

    return {
        "success": True,
        "message_id": message_id,
        "action": "deleted",
        "reason": reason,
    }


async def adelete_message(
    message_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """Async version of delete_message."""
    return await sync_to_async(delete_message, thread_sensitive=False)(
        message_id=message_id,
        reason=reason,
        moderator_id=moderator_id,
    )


def lock_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """
    Lock a thread to prevent new messages.

    Uses existing model method for proper audit logging.

    Args:
        thread_id: ID of the thread to lock
        reason: Reason for locking (stored in ModerationAction)
        moderator_id: User ID of the moderator

    Returns:
        Success status and details
    """
    return _moderate_thread("lock", thread_id, reason, moderator_id)


async def alock_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """Async version of lock_thread."""
    return await sync_to_async(lock_thread, thread_sensitive=False)(
        thread_id=thread_id,
        reason=reason,
        moderator_id=moderator_id,
    )


def unlock_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """
    Unlock a previously locked thread.

    Args:
        thread_id: ID of the thread to unlock
        reason: Reason for unlocking (stored in ModerationAction)
        moderator_id: User ID of the moderator

    Returns:
        Success status and details
    """
    return _moderate_thread("unlock", thread_id, reason, moderator_id)


async def aunlock_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """Async version of unlock_thread."""
    return await sync_to_async(unlock_thread, thread_sensitive=False)(
        thread_id=thread_id,
        reason=reason,
        moderator_id=moderator_id,
    )


def add_thread_message(
    thread_id: int,
    content: str,
    agent_config_id: int,
    creator_id: int,
) -> dict[str, Any]:
    """
    Post an agent message to a thread.

    Creates a ChatMessage with LLM type and agent_configuration set.

    Args:
        thread_id: ID of the thread
        content: Message content (markdown supported)
        agent_config_id: ID of the AgentConfiguration posting the message
        creator_id: User ID for the message creator attribution

    Returns:
        Created message details
    """
    from opencontractserver.agents.models import AgentConfiguration
    from opencontractserver.conversations.models import (
        ChatMessage,
        Conversation,
        MessageTypeChoices,
    )
    from opencontractserver.conversations.services import ConversationService

    # The agent writes for ``creator_id``, so it can post where they can.
    creator = get_user_or_none(creator_id)
    thread = BaseService.get_or_none(Conversation, thread_id, creator)
    if thread is None:
        raise ValueError(f"Thread with id={thread_id} does not exist.")
    if not ConversationService.can_post(creator, thread.pk):
        raise ValueError(
            f"Thread {thread_id} is locked, or user {creator_id} cannot post in it"
        )
    error = ConversationService.content_error(content)
    if error:
        raise ValueError(error)

    try:
        agent_config = AgentConfiguration.objects.get(pk=agent_config_id)
    except AgentConfiguration.DoesNotExist:
        raise ValueError(
            f"AgentConfiguration with id={agent_config_id} does not exist."
        )
    if not agent_config.is_active:  # Whoever manages it can see and so name it.
        raise ValueError(f"AgentConfiguration with id={agent_config_id} is not active.")

    # Create message with LLM type and agent attribution
    # Note: We set _skip_signals to prevent triggering additional corpus actions
    message = ChatMessage(
        conversation=thread,
        msg_type=MessageTypeChoices.LLM,
        content=content,
        creator_id=creator_id,
        agent_configuration=agent_config,
    )
    message._skip_signals = True
    message.save()

    logger.info(
        f"Agent message posted to thread {thread_id} (agent_config: {agent_config.name})"
    )

    return {
        "success": True,
        "message_id": message.id,
        "thread_id": thread_id,
        "content_preview": content[:200] if len(content) > 200 else content,
    }


async def aadd_thread_message(
    thread_id: int,
    content: str,
    agent_config_id: int,
    creator_id: int,
) -> dict[str, Any]:
    """Async version of add_thread_message."""
    return await sync_to_async(add_thread_message, thread_sensitive=False)(
        thread_id=thread_id,
        content=content,
        agent_config_id=agent_config_id,
        creator_id=creator_id,
    )


def pin_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """
    Pin a thread to the top of the list.

    Args:
        thread_id: ID of the thread to pin
        reason: Reason for pinning (stored in ModerationAction)
        moderator_id: User ID of the moderator

    Returns:
        Success status and details
    """
    return _moderate_thread("pin", thread_id, reason, moderator_id)


async def apin_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """Async version of pin_thread."""
    return await sync_to_async(pin_thread, thread_sensitive=False)(
        thread_id=thread_id,
        reason=reason,
        moderator_id=moderator_id,
    )


def unpin_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """
    Unpin a thread.

    Args:
        thread_id: ID of the thread to unpin
        reason: Reason for unpinning (stored in ModerationAction)
        moderator_id: User ID of the moderator

    Returns:
        Success status and details
    """
    return _moderate_thread("unpin", thread_id, reason, moderator_id)


async def aunpin_thread(
    thread_id: int,
    reason: str,
    moderator_id: int,
) -> dict[str, Any]:
    """Async version of unpin_thread."""
    return await sync_to_async(unpin_thread, thread_sensitive=False)(
        thread_id=thread_id,
        reason=reason,
        moderator_id=moderator_id,
    )
