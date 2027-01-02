"""Conversations: who reads and writes in them, and how they are moderated.

Who sees a conversation is decided in ``authorization/discussions.py``: a CHAT is for
its creator and those it is shared with, a THREAD follows its corpus and document.
"""

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.db.models import Count, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from opencontractserver.constants.conversations import MAX_MESSAGE_LENGTH
from opencontractserver.constants.truncation import MAX_DERIVED_MESSAGE_TITLE_CHARS
from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization import refused
from opencontractserver.shared.services.authorization.corpuses import active_paths
from opencontractserver.shared.services.authorization.discussions import (
    can_edit_message,
    can_remove,
    can_undo,
    changed_by,
    conversations,
    postable,
    readers,
)
from opencontractserver.shared.services.authorization.roles import (
    is_creator,
    owned_rows,
)
from opencontractserver.shared.services.authorization.standard import (
    readable_but_for_walls,
    shared_beyond,
)
from opencontractserver.shared.user_can_mixin import resolve_user_for_user_can
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.mention_parser import (
    link_message_to_resources,
    parse_mentions_from_content,
)
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.agents.models import AgentConfiguration
    from opencontractserver.conversations.models import ChatMessage, Conversation
    from opencontractserver.documents.models import Document

logger = logging.getLogger(__name__)


class SavedMessage(NamedTuple):
    """``mentions_linked`` is False if what the text mentions could not be linked."""

    message: "ChatMessage"
    mentions_linked: bool


class FiledMessage(NamedTuple):
    """A message as a file in the workspace of somebody, and the title it got."""

    document: "Document"
    title: str


def _title_of(message: "ChatMessage") -> str:
    """The first line of the text that says something, without the emphasis."""
    for raw_line in (message.content or "").splitlines():
        line = raw_line.strip().lstrip("#").strip()
        line = line.replace("*", "").replace("`", "").strip()
        if line:
            if len(line) > MAX_DERIVED_MESSAGE_TITLE_CHARS:
                line = line[:MAX_DERIVED_MESSAGE_TITLE_CHARS].rstrip() + "…"
            return line
    return f"Saved chat message {message.pk}"


def asked_in(message: "ChatMessage", corpus_id: int | None) -> bool:
    """Whether ``message`` asks for the approval of a call about this corpus.

    A chat about a document can be open in its corpus and without it, and does not say
    which. Requests from before this was stored do not either.
    """
    return (message.data or {}).get("corpus_id", corpus_id) == corpus_id


class ConversationService(BaseService):
    """Reading, writing and moderating conversations."""

    NOT_FOUND = "Conversation not found"
    MESSAGE_NOT_FOUND = "Message not found"
    LOCKED = "This thread is locked"
    NO_CHANGE = "The thread is in this state already"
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

    @staticmethod
    def _normalize_user(user: Optional[Any]) -> Any:
        """Return ``user`` unchanged, or an ``AnonymousUser`` when ``None``."""
        return user if user is not None else AnonymousUser()

    # --- participation and moderation ---------------------------------------

    @classmethod
    def can_read(cls, user: Optional[Any], conversation: Any) -> bool:
        """Whether ``user`` can read this loaded conversation right now."""
        return cls.user_has(
            conversation,
            cls._normalize_user(user),
            PermissionTypes.READ,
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
    def resumable(
        user: Any, *, document: Any = None, corpus: Any = None
    ) -> "QuerySet[Conversation]":
        """The conversations that ``user`` may go on with in a chat about this.

        Going on adds messages, so it takes the right to post. And the conversation has
        to be about the same document or corpus. Otherwise the sources from one would be
        written into the history of the other.
        """
        from opencontractserver.conversations.models import Conversation

        rows = postable(Conversation.objects.all(), user)
        if document is not None:
            # Document chats have no corpus binding. A document thread can bind both,
            # in which case even a standalone resume must match.
            return rows.filter(
                Q(chat_with_corpus__isnull=True) | Q(chat_with_corpus=corpus),
                chat_with_document=document,
            )
        if corpus is not None:
            rows = rows.filter(chat_with_corpus=corpus, chat_with_document__isnull=True)
        return rows

    @classmethod
    def find_request(
        cls, user: Any, message_id: int, *, document: Any = None, corpus: Any = None
    ) -> "ChatMessage | None":
        """The message with which an agent asked ``user`` for an approval in a chat about
        this, whether or not it still waits for the answer."""
        from opencontractserver.conversations.models import ChatMessage

        requests = ChatMessage.objects.filter(
            pk=message_id,
            conversation__in=cls.resumable(user, document=document, corpus=corpus),
            data__has_key="pending_tool_call",
        ).filter(
            # What an older one is about is not known, unless the chat says so.
            Q(data__has_key="corpus_id")
            | Q(conversation__chat_with_corpus__isnull=False)
        )
        # An agent writes in the name of the person it talks to.
        mine = owned_rows(requests, user).first()
        here = corpus.pk if corpus is not None else None
        return mine if mine is not None and asked_in(mine, here) else None

    @staticmethod
    def _held(conversation_id: int) -> "QuerySet[Conversation]":
        """The conversation. Reading it stops others from locking or deleting it.

        They wait until the transaction ends, or were first and are heard.
        """
        from opencontractserver.conversations.models import Conversation

        rows = Conversation.objects.select_for_update(of=("self",), no_key=True)
        return rows.filter(pk=conversation_id)

    @classmethod
    def start_thread(
        cls,
        user: Any,
        *,
        title: str,
        content: str,
        corpus_pk: Any = None,
        document_pk: Any = None,
        description: str | None = None,
    ) -> "ServiceResult[Conversation]":
        """Open a thread about a corpus, a document, or a document in a corpus.

        ``user`` reads what it is about. The thread and its first message are saved
        together, or not at all.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )
        from opencontractserver.corpuses.models import Corpus
        from opencontractserver.documents.models import Document

        if corpus_pk is None and document_pk is None:
            return ServiceResult.failure(
                "Either corpus_id or document_id (or both) must be provided"
            )
        corpus = document = None
        if corpus_pk is not None:
            corpus = cls.get_or_none(Corpus, corpus_pk, user)
            if corpus is None:
                return ServiceResult.failure(
                    "You do not have permission to create threads in this corpus"
                )
        if document_pk is not None:
            document = cls.get_or_none(
                Document, document_pk, user, wanted_for=PermissionTypes.COMMENT
            )
            if document is None or (
                corpus is not None
                and not active_paths(corpus.pk).filter(document=document).exists()
            ):
                return ServiceResult.failure(
                    "You do not have permission to create threads for this document"
                )

        with transaction.atomic():
            conversation = Conversation.objects.create(
                title=title,
                description=description or "",
                conversation_type=ConversationTypeChoices.THREAD.value,
                chat_with_corpus=corpus,
                chat_with_document=document,
                creator=user,
            )
            set_permissions_for_obj_to_user(
                user, conversation, [PermissionTypes.CRUD], is_new=True
            )
            posted = cls.post_message(user, content, conversation_id=conversation.pk)
            if not posted.ok:
                transaction.set_rollback(True)
                return ServiceResult.failure(posted.error)
        return ServiceResult.success(conversation)

    @classmethod
    def save_to_workspace(
        cls,
        user: Any,
        message_pk: Any,
        *,
        title: str | None = None,
        folder_name: str | None = None,
    ) -> "ServiceResult[FiledMessage]":
        """File a message that ``user`` can read among their own documents.

        Unlike a research report, the answer of an agent has no file of its own.
        """
        from opencontractserver.conversations.models import ChatMessage
        from opencontractserver.corpuses.services import WorkspaceService

        message = cls.get_or_none(ChatMessage, message_pk, user)
        if message is None:
            return ServiceResult.failure(cls.MESSAGE_NOT_FOUND)
        if not (message.content or "").strip():
            return ServiceResult.failure("This message has no content to save.")
        title = (title or "").strip() or _title_of(message)
        try:
            document = WorkspaceService.save_markdown(
                user=user,
                title=title,
                content=cls._workspace_markdown(user, message, title),
                folder_name=(folder_name or "").strip() or None,
            )
        except Exception:
            logger.exception(
                "Failed to save chat message %s to the workspace of user %s",
                message.pk,
                user.pk,
            )
            return ServiceResult.failure(
                "Could not save this message to your workspace."
            )
        return ServiceResult.success(FiledMessage(document, title))

    @classmethod
    def _workspace_markdown(cls, user: Any, message: "ChatMessage", title: str) -> str:
        """The file: a header that says where the message is from, and its text.

        Someone who reads it months later, outside the thread, would not know what it was
        an answer to. People can keep reading a message of their own after they lose its
        thread or corpus, so the header names only what ``user`` can still open. They
        asked for neither, so the audit trail does not say that they were refused.
        """
        from opencontractserver.conversations.models import Conversation
        from opencontractserver.corpuses.models import Corpus

        conversation = cls.get_or_none(
            Conversation, message.conversation_id, user, attempt=False
        )
        corpus = conversation and cls.get_or_none(
            Corpus, conversation.chat_with_corpus_id, user, attempt=False
        )
        created = message.created or timezone.now()

        header = [f"# {title}", ""]
        if corpus is not None:
            header.append(f"- **Corpus:** {corpus.title}")
        if conversation is not None and conversation.title:
            header.append(f"- **Conversation:** {conversation.title}")
        header.append(f"- **Saved from chat:** {created.date().isoformat()}")
        header.extend(["", "---", ""])
        return "\n".join(header) + "\n" + (message.content or "")

    @classmethod
    def post_message(
        cls,
        user: Any,
        content: str,
        *,
        conversation_id: Any = None,
        parent_id: Any = None,
        agent: "AgentConfiguration | None" = None,
    ) -> "ServiceResult[SavedMessage]":
        """Write in a conversation as ``user``, or reply to the message ``parent_id``.

        What the text mentions is linked, and mentioned agents are asked to answer. Not so
        for an ``agent`` that writes for ``user``: two of them could go on for ever. The
        message says that it is from the agent, and starts no action of the corpus.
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
            parent = cls.get_or_none(ChatMessage, parent_id, user)
            if parent is None or conversation_id not in (None, parent.conversation_id):
                return ServiceResult.failure(cls.MESSAGE_NOT_FOUND)
            conversation_id = parent.conversation_id
        conversation = cls.get_or_none(Conversation, conversation_id, user)
        if conversation is None:
            return ServiceResult.failure(cls.NOT_FOUND)

        with transaction.atomic():
            if postable(cls._held(conversation.pk), user).first() is None:
                return ServiceResult.failure(cls.LOCKED)
            message = ChatMessage(
                conversation=conversation,
                msg_type=MessageTypeChoices.HUMAN,
                content=content.strip(),
                parent_message=parent,
                creator=user,
            )
            if agent is not None:
                message.msg_type = MessageTypeChoices.LLM
                message.agent_configuration = agent
                message._skip_signals = True
                message.save()
                return ServiceResult.success(SavedMessage(message, True))
            message.save()
            set_permissions_for_obj_to_user(
                user, message, [PermissionTypes.CRUD], is_new=True
            )
            linked = cls._follow_mentions(user, message)
        return ServiceResult.success(SavedMessage(message, linked))

    @classmethod
    def edit_message(
        cls, user: Any, message_id: Any, content: str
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
        message = cls.get_message_for_edit(user, message_id)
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
    def get_message_for_edit(cls, user: Any, message_id: Any) -> Any | None:
        """Return a message ``user`` may edit, or ``None``.

        ``discussions.py::can_edit_message`` is the rule.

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
        if can_edit_message(user, message):
            return message
        refused(user, message, PermissionTypes.UPDATE)
        return None

    @staticmethod
    def keep_closed(matter: Any) -> None:
        """Before ``matter`` is deleted: threads closed to their creator stay closed.

        They lose the link to the corpus or document, and with it the reason. A thread
        about both follows its corpus, whatever happens to the document. Walls do not
        count, because they go around the threads instead (``hand_down``).
        """
        from opencontractserver.conversations.models import Conversation
        from opencontractserver.corpuses.models import Corpus

        if isinstance(matter, Corpus):
            threads = Conversation.all_objects.filter(chat_with_corpus=matter)
        else:
            threads = Conversation.all_objects.filter(
                chat_with_document=matter, chat_with_corpus__isnull=True
            )
        this = type(matter).objects.filter(pk=matter.pk)
        people = get_user_model().objects.filter(pk__in=threads.values("creator"))
        for creator in people:
            is_open = this.filter(readable_but_for_walls(type(matter), creator))
            if not is_open.exists():
                threads.filter(creator=creator).update(closed_to_creator=True)

    # The field that an action sets, and to what.
    _STATES = {
        "lock": ("is_locked", True),
        "unlock": ("is_locked", False),
        "pin": ("is_pinned", True),
        "unpin": ("is_pinned", False),
    }

    @classmethod
    def may_run(cls, user: Any, row: Any, action: str) -> bool:
        """Whether ``moderate`` would run ``action`` on this conversation for ``user``, or
        ``delete`` remove this message and record why. Only asks, and leaves no record.
        """
        if action == "soft_delete_message":
            return can_remove(user, row)
        return row.can_moderate(user, action)

    @classmethod
    def moderate(
        cls,
        user: Any,
        conversation_id: Any,
        action: str,
        reason: str | None = "",
        *,
        again: bool = True,
    ) -> "ServiceResult[Any]":
        """Run one moderation ``action`` on a conversation.

        ``action`` is the ``Conversation`` method to call: ``lock``,
        ``unlock``, ``pin``, ``unpin``, ``soft_delete_thread`` or
        ``restore_thread``. The method logs the ``ModerationAction``. A missing
        conversation and one the user may not moderate give the same error.

        The result carries the conversation only for someone who can also read
        it: moderating a thread is not a way to read one. Without ``again`` it is
        ``NO_CHANGE`` for a thread that is, say, locked already.
        """
        from opencontractserver.conversations.models import Conversation

        rows = (
            Conversation.all_objects
            if action == "restore_thread"
            else Conversation.objects
        )
        with transaction.atomic():
            conversation = rows.select_for_update().filter(pk=conversation_id).first()
            if conversation is None:
                return ServiceResult.failure(cls.NOT_FOUND)
            if not conversation.can_moderate(user, action):
                refused(user, conversation, changed_by(action))
                return ServiceResult.failure(cls.NOT_FOUND)
            if not again and action in cls._STATES:
                field, value = cls._STATES[action]
                if getattr(conversation, field) == value:
                    return ServiceResult.failure(cls.NO_CHANGE)
            # Asked of ``all_objects`` so a removed or restored thread still counts.
            readable = conversations(
                Conversation.all_objects.filter(pk=conversation.pk), user
            ).exists()
            getattr(conversation, action)(user, reason or "")
        return ServiceResult.success(conversation if readable else None)

    @classmethod
    def delete(
        cls, user: Any, model: Any, pk: Any, *, reason: str | None = None
    ) -> "ServiceResult[Any]":
        """Remove a ``Conversation`` or a ``ChatMessage``. The row itself stays.

        It takes READ, and DELETE on the row or the power to moderate the
        conversation. Removing the work of someone else is recorded, and its
        author is told. An author who takes back their own is not moderating.

        With a ``reason``, even an empty one, it is a moderator's decision: it is always
        recorded, and takes no READ of a moderator, as in ``moderate``.
        """
        from opencontractserver.conversations.models import (
            Conversation,
            ModerationActionType,
            record_moderation,
        )

        with transaction.atomic():
            # Of two people who delete it at once, the second finds it gone.
            rows = model.objects.select_for_update()
            if reason is None and cls.get_or_none(model, pk, user) is None:
                rows = rows.none()
            row = rows.filter(pk=pk).first()
            if row is None:
                return ServiceResult.failure(cls.NOT_FOUND)
            if not can_remove(user, row):
                refused(user, row, PermissionTypes.DELETE)
                return ServiceResult.failure(cls.NOT_FOUND)
            if is_creator(user, row) and reason is None:
                row.deleted_at = timezone.now()
                row.save(update_fields=["deleted_at"])
            else:
                action_type = (
                    ModerationActionType.DELETE_THREAD
                    if isinstance(row, Conversation)
                    else ModerationActionType.DELETE_MESSAGE
                )
                record_moderation(
                    row, user, action_type, reason or "", deleted_at=timezone.now()
                )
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
        if about is None:
            return ServiceResult.failure(cls.ACTION_NOT_FOUND)
        if not thread.can_moderate(user):
            refused(user, about, PermissionTypes.UPDATE)
            return ServiceResult.failure(cls.ACTION_NOT_FOUND)
        if action.action_type not in cls._INVERSE:
            return ServiceResult.failure(
                f"Action type '{action.action_type}' cannot be rolled back"
            )
        inverse, method = cls._INVERSE[action.action_type]
        if not can_undo(action, thread, user, method):
            refused(user, about, PermissionTypes.UPDATE)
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
    def is_private_chat_of(conversation_id: int | None, user_id: int) -> bool:
        """Whether a conversation is a chat that only ``user_id`` can read.

        True when the user created it, it is an agent chat (not a discussion
        thread), it is not public and nobody else has been granted access.
        What an agent says there reaches no one but that user. ``None`` is a chat
        that they are about to start, which begins like that.
        """
        if conversation_id is None:
            return True

        from opencontractserver.conversations.models import (
            Conversation,
            ConversationTypeChoices,
        )

        chats = Conversation.objects.filter(
            conversation_type=ConversationTypeChoices.CHAT, is_public=False
        )
        own = owned_rows(chats, resolve_user_for_user_can(user_id))
        chat = own.filter(pk=conversation_id).first()
        return chat is not None and not shared_beyond(chat, user_id)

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
    def get_threads_for_corpus(cls, user: Optional[Any], corpus_id: int) -> QuerySet:
        """
        Get all visible THREAD conversations for a corpus.

        Args:
            user: The user to filter visibility for. None is treated as anonymous.
            corpus_id: The corpus ID to get threads for.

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
            cls.filter_visible(Conversation, user)
            .filter(
                conversation_type=ConversationTypeChoices.THREAD,
                chat_with_corpus_id=corpus_id,
            )
            .order_by("-is_pinned", "-created")
        )

    @classmethod
    def get_corpus_thread(
        cls, user: Optional[Any], corpus_id: int, thread_id: Any
    ) -> "Conversation | None":
        """One of ``get_threads_for_corpus``, or ``None``."""
        user = cls._normalize_user(user)
        return cls.find(cls.get_threads_for_corpus(user, corpus_id), thread_id, user)

    @classmethod
    def get_messages(
        cls, user: Optional[Any], conversation: Any
    ) -> "QuerySet[ChatMessage]":
        """The messages of a conversation that ``user`` can read, oldest first."""
        from opencontractserver.conversations.models import ChatMessage

        return (
            cls.filter_visible(ChatMessage, cls._normalize_user(user))
            .filter(conversation=conversation)
            .order_by("created_at")
        )

    @classmethod
    def with_message_counts(
        cls, user: Optional[Any], rows: "QuerySet[Conversation]"
    ) -> "QuerySet[Conversation]":
        """``rows`` with the number of messages that ``user`` can read as
        ``message_count``."""
        counts = (
            cls.get_messages(user, OuterRef("pk"))
            .order_by()
            .values("conversation")
            .annotate(number=Count("pk"))
            .values("number")
        )
        return rows.annotate(message_count=Coalesce(Subquery(counts), 0))

    @classmethod
    def get_corpus_conversation_counts(
        cls, user: Optional[Any], corpus_id: int
    ) -> tuple[int, int]:
        """
        Get thread and chat counts for a corpus in a single visibility check.

        Args:
            user: The user to filter visibility for. None is treated as anonymous.
            corpus_id: The corpus ID to get counts for.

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
        visible_corpus_conversations = cls.filter_visible(Conversation, user).filter(
            chat_with_corpus_id=corpus_id
        )

        thread_count = visible_corpus_conversations.filter(
            conversation_type=ConversationTypeChoices.THREAD
        ).count()
        chat_count = visible_corpus_conversations.filter(
            conversation_type=ConversationTypeChoices.CHAT
        ).count()

        return thread_count, chat_count
