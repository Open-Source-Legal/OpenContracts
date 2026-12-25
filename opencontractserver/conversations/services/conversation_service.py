"""Conversation service — permission-aware conversation visibility queries.

``ConversationService`` provides classmethod helpers with request-level
caching to efficiently check conversation visibility and retrieve threads
for corpus/document contexts.

It implements the bifurcated permission model:
- CHAT type: Restrictive (creator + explicit permissions + public)
- THREAD type: Context-based (inherits visibility from corpus/document)

Migrated from ``conversations/query_optimizer.py`` as Phase 4 of the
service-layer centralization roadmap. The previous instance-based
``ConversationQueryOptimizer`` / ``get_request_optimizer(request)`` style
is retired in favour of the standard ``BaseService`` convention: every
public method is a classmethod taking an optional ``request`` kwarg,
threaded into the request-scoped cache. See
docs/refactor_plans/2026-05-19-service-layer-centralization-design.md.
"""

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from opencontractserver.constants.conversations import MAX_MESSAGE_LENGTH
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization import log_denial
from opencontractserver.shared.services.authorization.discussions import (
    can_undo,
    conversations,
    postable,
    readers,
    walled_off,
)
from opencontractserver.shared.services.authorization.roles import (
    is_creator,
    site_admin,
)
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.mention_parser import (
    link_message_to_resources,
    parse_mentions_from_content,
)
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.conversations.models import ChatMessage, Conversation

logger = logging.getLogger(__name__)


class SavedMessage(NamedTuple):
    """``mentions_linked`` is False if what the text mentions could not be linked."""

    message: "ChatMessage"
    mentions_linked: bool


class ConversationService(BaseService):
    """Permission-aware conversation visibility queries.

    Caching is request-scoped: pass ``request`` (``info.context`` in GraphQL
    resolvers) so repeated visibility checks within one request share the
    visible-conversation-id set. When ``request`` is ``None`` (Celery /
    internal callers) each call recomputes — there is no cross-request state.
    """

    NOT_FOUND = "Conversation not found"
    MESSAGE_NOT_FOUND = "Message not found"
    LOCKED = "This thread is locked"
    EMPTY = "Message content cannot be empty"
    TOO_LONG = f"Message content exceeds {MAX_MESSAGE_LENGTH} characters"
    ACTION_NOT_FOUND = (
        "Moderation action not found, or you do not have permission to roll it back"
    )
    ACTION_SUPERSEDED = "This action was already rolled back, or repeated since"

    # Kinds of ``ModerationAction`` that can be rolled back: the kind that records
    # it, and the method that does it.
    _INVERSE = {
        "delete_message": ("restore_message", "restore_message"),
        "delete_thread": ("restore_thread", "restore_thread"),
        "lock_thread": ("unlock_thread", "unlock"),
        "pin_thread": ("unpin_thread", "unpin"),
    }

    # Request attribute prefix for the cached visible-conversation-id set.
    _VISIBLE_CONVERSATION_IDS_CACHE_KEY = "_conversation_visible_ids"

    @staticmethod
    def _normalize_user(user: Optional[Any]) -> Any:
        """Return ``user`` unchanged, or an ``AnonymousUser`` when ``None``."""
        return user if user is not None else AnonymousUser()

    @classmethod
    def _get_visible_conversation_ids(
        cls, user: Any, *, request: Optional[Any] = None
    ) -> set:
        """
        Get the set of conversation IDs visible to ``user``.

        When ``request`` is provided the set is cached on the request,
        keyed by user, so repeated visibility checks share the subquery.

        Returns:
            Set of conversation IDs the user can see.
        """
        from opencontractserver.conversations.models import Conversation

        # scoped admin access, 2026-05: admins computed like a normal user (no superuser short-circuit).
        cache_key = (
            f"{cls._VISIBLE_CONVERSATION_IDS_CACHE_KEY}_{getattr(user, 'id', None)}"
        )
        if request is not None and hasattr(request, cache_key):
            return getattr(request, cache_key)

        visible_ids = set(
            Conversation.objects.visible_to_user(user).values_list("id", flat=True)
        )
        if request is not None:
            setattr(request, cache_key, visible_ids)
        return visible_ids

    @classmethod
    def check_conversation_visibility(
        cls, user: Optional[Any], conversation_id: int, *, request: Optional[Any] = None
    ) -> bool:
        """
        Check if user can see a specific conversation (IDOR-safe).

        This method is safe to use in mutation resolvers where you need
        to verify access without revealing whether the object exists.

        Args:
            user: The user to check visibility for. None is treated as anonymous.
            conversation_id: The ID of the conversation to check.
            request: Optional request object for request-level caching.

        Returns:
            True if user can see the conversation, False otherwise.
            Returns False for both non-existent and inaccessible conversations.
        """
        user = cls._normalize_user(user)
        # scoped admin access, 2026-05: admins computed like a normal user (no superuser short-circuit).
        return conversation_id in cls._get_visible_conversation_ids(
            user, request=request
        )

    # --- participation and moderation ---------------------------------------

    @classmethod
    def can_read(
        cls, user: Optional[Any], conversation: Any, *, request: Optional[Any] = None
    ) -> bool:
        """Whether ``user`` can read this loaded conversation right now."""
        return cls.user_has(
            conversation,
            cls._normalize_user(user),
            PermissionTypes.READ,
            request=request,
        )

    @staticmethod
    def filter_readers(conversation: Any, user_ids: Iterable[int]) -> set[int]:
        """The ids among ``user_ids`` whose users can read ``conversation`` now.

        Having written in a thread does not keep it readable. Anything that
        carries a thread's content to its participants asks this first.
        """
        return {user.pk for user in readers(conversation, user_ids)}

    @staticmethod
    def can_post(user: Any, conversation_id: int) -> bool:
        """Whether ``user`` can write in this conversation right now."""
        from opencontractserver.conversations.models import Conversation

        rows = Conversation.objects.filter(pk=conversation_id)
        return postable(rows, user).exists()

    @staticmethod
    def _held(conversation_id: int) -> "QuerySet[Conversation]":
        """The conversation. Reading it stops others from locking or deleting it.

        They wait until the transaction ends, or were first and are heard.
        """
        from opencontractserver.conversations.models import Conversation

        rows = Conversation.objects.select_for_update(of=("self",), no_key=True)
        return rows.filter(pk=conversation_id)

    @classmethod
    def post_message(
        cls,
        user: Any,
        content: str,
        *,
        conversation_id: Any = None,
        parent_id: Any = None,
        request: Optional[Any] = None,
    ) -> "ServiceResult[SavedMessage]":
        """Write in a conversation as ``user``, or reply to the message ``parent_id``.

        What the text mentions is linked, and mentioned agents are asked to answer.
        """
        from opencontractserver.conversations.models import (
            ChatMessage,
            Conversation,
            MessageTypeChoices,
        )

        error = cls.content_error(content)
        if error:
            return ServiceResult.failure(error)
        parent = None
        if parent_id is not None:
            parent = cls.get_or_none(ChatMessage, parent_id, user, request=request)
            if parent is None or conversation_id not in (None, parent.conversation_id):
                return ServiceResult.failure(cls.MESSAGE_NOT_FOUND)
            conversation_id = parent.conversation_id
        conversation = cls.get_or_none(
            Conversation, conversation_id, user, request=request
        )
        if conversation is None:
            return ServiceResult.failure(cls.NOT_FOUND)

        with transaction.atomic():
            if postable(cls._held(conversation.pk), user).first() is None:
                return ServiceResult.failure(cls.LOCKED)
            message = ChatMessage.objects.create(
                conversation=conversation,
                msg_type=MessageTypeChoices.HUMAN,
                content=content.strip(),
                parent_message=parent,
                creator=user,
            )
            set_permissions_for_obj_to_user(
                user, message, [PermissionTypes.CRUD], is_new=True, request=request
            )
            linked = cls._follow_mentions(user, message)
        return ServiceResult.success(SavedMessage(message, linked))

    @classmethod
    def edit_message(
        cls, user: Any, message_id: Any, content: str, *, request: Optional[Any] = None
    ) -> "ServiceResult[SavedMessage]":
        """Replace the text of a message, and with it what the message mentions.

        Every agent that the new text mentions is asked to answer, also one that
        was mentioned before: its answer belonged to the old text. The answer of an
        agent cannot be edited, because it would still look like the agent's.
        """
        from opencontractserver.conversations.models import MessageTypeChoices

        error = cls.content_error(content)
        if error:
            return ServiceResult.failure(error)
        message = cls.get_message_for_edit(user, message_id, request=request)
        if message is None:
            return ServiceResult.failure(cls.MESSAGE_NOT_FOUND)
        if message.msg_type != MessageTypeChoices.HUMAN:
            return ServiceResult.failure("Only what a person wrote can be edited")

        with transaction.atomic():
            conversation = cls._held(message.conversation_id).first()
            if conversation is None or conversation.is_locked:
                return ServiceResult.failure(cls.LOCKED)
            if message.deleted_at:
                return ServiceResult.failure("Cannot edit a deleted message")
            message.content = content.strip()
            message.source_document = None
            message.save(update_fields=["content", "source_document", "modified"])
            message.source_annotations.clear()
            message.mentioned_agents.clear()
            linked = cls._follow_mentions(user, message)
        return ServiceResult.success(SavedMessage(message, linked))

    @classmethod
    def content_error(cls, content: str) -> str:
        """The limits for every way of writing a message."""
        text = (content or "").strip()
        if not text:
            return cls.EMPTY
        return cls.TOO_LONG if len(text) > MAX_MESSAGE_LENGTH else ""

    @staticmethod
    def _follow_mentions(user: Any, message: "ChatMessage") -> bool:
        """Link what the text mentions and ask mentioned agents to answer ``user``.

        Never costs the user their message: returns False if it goes wrong.
        """
        from opencontractserver.tasks.agent_tasks import (
            trigger_agent_responses_for_message,
        )

        try:
            with transaction.atomic():
                linked = link_message_to_resources(
                    message, parse_mentions_from_content(message.content)
                )
        except Exception:
            logger.exception("Could not link the mentions in message %s", message.pk)
            message.refresh_from_db(fields=["source_document"])
            return False
        if linked["agents_linked"]:
            # A worker cannot see the message before it is committed. A broker that
            # is down is logged, and the message stays.
            transaction.on_commit(
                lambda: trigger_agent_responses_for_message.delay(
                    message_id=message.pk, user_id=user.pk
                ),
                robust=True,
            )
        return True

    @classmethod
    def get_message_for_edit(
        cls, user: Any, message_id: Any, *, request: Optional[Any] = None
    ) -> Any | None:
        """Return a message ``user`` may edit, or ``None``.

        Editing takes part in the conversation, so it needs READ on it. An
        author who can no longer read a thread keeps their message but cannot
        change what the remaining participants see. After that, the editor
        needs rights on the message itself or to moderate the thread.

        Soft-deleted messages are returned too, so the caller can say so.
        """
        from opencontractserver.conversations.models import ChatMessage

        message = (
            ChatMessage.all_objects.select_related(
                "conversation",
                "conversation__chat_with_corpus",
                "conversation__chat_with_document",
                "creator",
            )
            .filter(pk=message_id)
            .first()
        )
        if message is None:
            return None
        conversation = message.conversation
        if walled_off(user, conversation) or not (
            site_admin(user) or cls.can_read(user, conversation, request=request)
        ):
            return None
        # Nobody reads a deleted message, so its author is recognized here.
        if (
            is_creator(user, message)
            or cls.user_has(message, user, PermissionTypes.CRUD, request=request)
            or conversation.can_moderate(user, "edit_message")
        ):
            return message
        return None

    @classmethod
    def moderate(
        cls, user: Any, conversation_id: Any, action: str, reason: str | None = ""
    ) -> "ServiceResult[Any]":
        """Run one moderation ``action`` on a conversation.

        ``action`` is the ``Conversation`` method to call: ``lock``,
        ``unlock``, ``pin``, ``unpin``, ``soft_delete_thread`` or
        ``restore_thread``. The method logs the ``ModerationAction``. A missing
        conversation and one the user may not moderate give the same error.

        The result carries the conversation only for someone who can also read
        it: moderating a thread is not a way to read one.
        """
        from opencontractserver.conversations.models import Conversation

        rows = (
            Conversation.all_objects
            if action == "restore_thread"
            else Conversation.objects
        )
        with transaction.atomic():
            conversation = rows.select_for_update().filter(pk=conversation_id).first()
            if conversation is None or not conversation.can_moderate(user, action):
                return ServiceResult.failure(cls.NOT_FOUND)
            # Asked of ``all_objects`` so a removed or restored thread still counts.
            readable = conversations(
                Conversation.all_objects.filter(pk=conversation.pk), user
            ).exists()
            getattr(conversation, action)(user, reason or "")
        return ServiceResult.success(conversation if readable else None)

    @classmethod
    def delete(
        cls, user: Any, model: Any, pk: Any, *, request: Optional[Any] = None
    ) -> "ServiceResult[Any]":
        """Remove a ``Conversation`` or a ``ChatMessage``. The row itself stays.

        It takes READ, and DELETE on the row or the power to moderate the
        conversation. Removing the work of someone else is recorded, and its
        author is told. An author who takes back their own is not moderating.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ModerationActionType,
            record_moderation,
        )

        with transaction.atomic():
            row = cls.get_or_none(model, pk, user, request=request)
            # Of two people who delete it at once, the second finds it gone.
            row = row and model.objects.select_for_update().filter(pk=row.pk).first()
            if row is None:
                return ServiceResult.failure(cls.NOT_FOUND)
            if isinstance(row, Conversation):
                conversation, method = row, "soft_delete_thread"
                action_type = ModerationActionType.DELETE_THREAD
            else:
                conversation, method = row.conversation, "soft_delete_message"
                action_type = ModerationActionType.DELETE_MESSAGE
            if not (
                cls.user_has(row, user, PermissionTypes.DELETE, request=request)
                or conversation.can_moderate(user, method)
            ):
                log_denial(user, row, PermissionTypes.DELETE)
                return ServiceResult.failure(cls.NOT_FOUND)
            if is_creator(user, row):
                row.deleted_at = timezone.now()
                row.save(update_fields=["deleted_at"])
            else:
                record_moderation(row, user, action_type, deleted_at=timezone.now())
        cls.log_action("Deleted", row, user)
        return ServiceResult.success(row)

    @classmethod
    def roll_back(
        cls, user: Any, action_id: Any, reason: str | None = ""
    ) -> "ServiceResult[Any]":
        """Take back the ``ModerationAction`` with this ID by running its inverse.

        The result carries the action that records it. Only the last word on a
        thread or message can be taken back: an older record must not bring back
        what was removed again since.
        """
        from opencontractserver.conversations.models import (
            ChatMessage,
            ModerationAction,
        )

        action = (
            ModerationAction.objects.select_related(
                "conversation", "message__conversation"
            )
            .filter(pk=action_id)
            .first()
        )
        # Someone who does not moderate the thread learns nothing about it.
        if action is None:
            return ServiceResult.failure(cls.ACTION_NOT_FOUND)
        about = action.message or action.conversation
        thread = about.conversation if isinstance(about, ChatMessage) else about
        if about is None or not thread.can_moderate(user):
            return ServiceResult.failure(cls.ACTION_NOT_FOUND)
        if action.action_type not in cls._INVERSE:
            return ServiceResult.failure(
                f"Action type '{action.action_type}' cannot be rolled back"
            )
        inverse, method = cls._INVERSE[action.action_type]
        if not can_undo(action, thread, user, method):
            return ServiceResult.failure(
                "You don't have permission to rollback this action"
            )
        with transaction.atomic():
            target = type(about).all_objects.select_for_update().get(pk=about.pk)
            field = "conversation" if about is thread else "message"
            if ModerationAction.objects.filter(
                **{field: target},
                action_type__in=(action.action_type, inverse),
                pk__gt=action.pk,
            ).exists():
                return ServiceResult.failure(cls.ACTION_SUPERSEDED)
            return ServiceResult.success(
                getattr(target, method)(user, reason or "Rollback")
            )

    @staticmethod
    def is_private_chat_of(conversation_id: int, user_id: int) -> bool:
        """Whether a conversation is a chat that only ``user_id`` can read.

        True when the user created it, it is an agent chat (not a discussion
        thread), it is not public and nobody else has been granted access.
        What an agent says there reaches no one but that user.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationGroupObjectPermission,
            ConversationTypeChoices,
            ConversationUserObjectPermission,
        )

        owned = Conversation.objects.filter(
            pk=conversation_id,
            creator_id=user_id,
            conversation_type=ConversationTypeChoices.CHAT,
            is_public=False,
        ).exists()
        if not owned:
            return False
        shared_with_users = (
            ConversationUserObjectPermission.objects.filter(
                content_object_id=conversation_id
            )
            .exclude(user_id=user_id)
            .exists()
        )
        shared_with_groups = ConversationGroupObjectPermission.objects.filter(
            content_object_id=conversation_id
        ).exists()
        return not (shared_with_users or shared_with_groups)

    @staticmethod
    def has_messages_from_others(conversation: Any) -> bool:
        """Whether anyone but the conversation's creator has written in it.

        Agent replies are recorded against the user the agent answered, so a
        chat only its creator has used has no other author.
        """
        return (
            conversation.chat_messages.filter(deleted_at__isnull=True)
            .exclude(creator_id=conversation.creator_id)
            .exists()
        )

    @classmethod
    def get_threads_for_corpus(
        cls, user: Optional[Any], corpus_id: int, *, request: Optional[Any] = None
    ) -> QuerySet:
        """
        Get all visible THREAD conversations for a corpus.

        Args:
            user: The user to filter visibility for. None is treated as anonymous.
            corpus_id: The corpus ID to get threads for.
            request: Accepted for service-layer API consistency; the visibility
                subquery here is not request-cached.

        Returns:
            QuerySet of Conversation objects (THREAD type only) visible
            to the user and linked to the specified corpus.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )

        user = cls._normalize_user(user)
        return (
            Conversation.objects.visible_to_user(user)
            .filter(
                conversation_type=ConversationTypeChoices.THREAD,
                chat_with_corpus_id=corpus_id,
            )
            .order_by("-is_pinned", "-created")
        )

    @classmethod
    def get_threads_for_document(
        cls, user: Optional[Any], document_id: int, *, request: Optional[Any] = None
    ) -> QuerySet:
        """
        Get all visible THREAD conversations for a document.

        Args:
            user: The user to filter visibility for. None is treated as anonymous.
            document_id: The document ID to get threads for.
            request: Accepted for service-layer API consistency; the visibility
                subquery here is not request-cached.

        Returns:
            QuerySet of Conversation objects (THREAD type only) visible
            to the user and linked to the specified document.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )

        user = cls._normalize_user(user)
        return (
            Conversation.objects.visible_to_user(user)
            .filter(
                conversation_type=ConversationTypeChoices.THREAD,
                chat_with_document_id=document_id,
            )
            .order_by("-is_pinned", "-created")
        )

    @classmethod
    def get_chats_for_user(
        cls, user: Optional[Any], *, request: Optional[Any] = None
    ) -> QuerySet:
        """
        Get all CHAT conversations created by or shared with the user.

        Args:
            user: The user to filter visibility for. None is treated as anonymous.
            request: Accepted for service-layer API consistency; the visibility
                subquery here is not request-cached.

        Returns:
            QuerySet of Conversation objects (CHAT type only) visible
            to the user.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )

        user = cls._normalize_user(user)
        return (
            Conversation.objects.visible_to_user(user)
            .filter(conversation_type=ConversationTypeChoices.CHAT)
            .order_by("-created")
        )

    @classmethod
    def get_corpus_conversation_counts(
        cls, user: Optional[Any], corpus_id: int, *, request: Optional[Any] = None
    ) -> tuple[int, int]:
        """
        Get thread and chat counts for a corpus in a single visibility check.

        This is more efficient than calling get_threads_for_corpus() and
        get_chats_for_user() separately, as it only executes the visibility
        subqueries once.

        Args:
            user: The user to filter visibility for. None is treated as anonymous.
            corpus_id: The corpus ID to get counts for.
            request: Accepted for service-layer API consistency.

        Returns:
            Tuple of (thread_count, chat_count) for visible conversations.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )

        user = cls._normalize_user(user)

        # Share the visibility QuerySet so the corpus-visibility subquery is
        # only constructed once; the two .count() calls below each issue their
        # own COUNT(*) round-trip but reuse that subquery.
        visible_corpus_conversations = Conversation.objects.visible_to_user(
            user
        ).filter(chat_with_corpus_id=corpus_id)

        thread_count = visible_corpus_conversations.filter(
            conversation_type=ConversationTypeChoices.THREAD
        ).count()
        chat_count = visible_corpus_conversations.filter(
            conversation_type=ConversationTypeChoices.CHAT
        ).count()

        return thread_count, chat_count
