"""Who writes in a conversation, and who moderates it.

``ConversationService`` has these questions. Owners moderate their own discussions, and
delegates need the matching power. Who reads a conversation is its policy
(``authorization/discussions.py``).
"""

from __future__ import annotations

from django.db.models import Q

from opencontractserver.conversations.models import (
    Conversation,
    ConversationTypeChoices,
    CorpusModerator,
)
from opencontractserver.conversations.models import ModeratorPermissionChoices as Power
from opencontractserver.shared.services.authorization.discussions import (
    lost_threads,
    walled_off,
)
from opencontractserver.shared.services.authorization.ethical_walls import (
    fence,
    scope_fence,
    walled,
)
from opencontractserver.shared.services.authorization.other_rules import also_decides
from opencontractserver.shared.services.authorization.roles import (
    is_creator,
    site_admin,
)
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.user_can_mixin import is_deactivated
from opencontractserver.types.enums import PermissionTypes

# What the methods of moderation do to a thread, and to a message in it.
_CHANGES_THREAD = {
    "lock": PermissionTypes.UPDATE,
    "unlock": PermissionTypes.UPDATE,
    "pin": PermissionTypes.UPDATE,
    "unpin": PermissionTypes.UPDATE,
    "restore_thread": PermissionTypes.UPDATE,
    "soft_delete_thread": PermissionTypes.DELETE,
}
_CHANGES_MESSAGE = {
    "edit_message": PermissionTypes.UPDATE,
    "restore_message": PermissionTypes.UPDATE,
    "soft_delete_message": PermissionTypes.DELETE,
}


class ModerationRules(BaseService):
    """See the module."""

    @staticmethod
    def changed_by(action: str) -> PermissionTypes:
        """What ``action`` does to the thread or message, for ``refused``."""
        return {**_CHANGES_THREAD, **_CHANGES_MESSAGE}[action]

    @staticmethod
    def _started(conversation, user) -> bool:
        """Whoever started a thread has a say in it as long as its matter is open to them."""
        return is_creator(user, conversation) and conversation.pk not in lost_threads(
            user
        )

    @staticmethod
    def _has_to_stay(user, conversation, action: str | None, message) -> bool:
        """Whether a wall, such as a legal hold, stops what ``action`` does to the row."""
        if action in _CHANGES_THREAD:
            return walled(user, conversation, _CHANGES_THREAD[action])
        if action in _CHANGES_MESSAGE and message is not None:
            return walled(user, message, _CHANGES_MESSAGE[action])
        return False

    @classmethod
    def can_moderate(
        cls, conversation, user, action: str | None = None, message=None
    ) -> bool:
        """Whoever started a conversation moderates it, and so do those over its context.

        ``message`` is the one that ``action`` is about, if it is about one.
        """
        if not getattr(user, "is_authenticated", False) or is_deactivated(user):
            return False
        if walled_off(user, conversation):
            return False
        if cls._has_to_stay(user, conversation, action, message):
            return False
        return cls._started(conversation, user) or cls._moderates_context(
            conversation, user, action
        )

    @classmethod
    def can_edit_message(cls, user, message) -> bool:
        """Editing takes part in the conversation, so it needs READ on that.

        An author who can no longer read a thread keeps their message, but cannot change what
        the remaining participants see. After that it takes rights on the message itself, or
        the power to moderate the thread.
        """
        conversation = message.conversation
        if walled_off(user, conversation) or is_deactivated(user):
            return False
        if cls._has_to_stay(user, conversation, "edit_message", message):
            return False
        if not (
            site_admin(user) or cls.user_has(conversation, user, PermissionTypes.READ)
        ):
            return False
        # Nobody reads a deleted message, so its author is recognized here.
        return (
            is_creator(user, message)
            or cls.user_has(message, user, PermissionTypes.CRUD)
            or cls.can_moderate(conversation, user, "edit_message", message)
        )

    @classmethod
    def can_remove(cls, user, row) -> bool:
        """Delete a conversation or a message that ``user`` can read: by DELETE on it, or by
        moderating the thread."""
        if isinstance(row, Conversation):
            conversation, action, message = row, "soft_delete_thread", None
        else:
            conversation, action, message = row.conversation, "soft_delete_message", row
        return cls.user_has(row, user, PermissionTypes.DELETE) or cls.can_moderate(
            conversation, user, action, message
        )

    @classmethod
    def can_undo(cls, action, conversation, user, method: str) -> bool:
        """Whether ``user`` may take back a moderation ``action`` in ``conversation``.

        It takes the power to run ``method``, its inverse. Having started the thread is
        not enough to bring back a message of one's own that someone else removed.
        """
        message = action.message
        if not cls.can_moderate(conversation, user, method, message):
            return False
        return (
            message is None
            or not is_creator(user, message)
            or action.moderator_id == user.pk
            or cls._moderates_context(conversation, user, method)
        )

    @staticmethod
    def _moderates_context(conversation, user, action: str | None) -> bool:
        """Threads are moderated by their context's owners. A chat has no moderators."""
        if site_admin(user):
            return True
        if conversation.conversation_type != ConversationTypeChoices.THREAD:
            # Owning the corpus or document a chat is about gives no say over it.
            return False
        corpus = conversation.chat_with_corpus
        if corpus and is_creator(user, corpus):
            return True
        document = conversation.chat_with_document
        if document and is_creator(user, document):
            return True
        if not corpus:
            return False

        moderator = CorpusModerator.objects.filter(corpus=corpus, user=user).first()
        if moderator is None or not isinstance(moderator.permissions, list):
            return False
        if action is None:
            # History/role checks never authorize a mutation.
            return bool(moderator.permissions)
        required = {
            "lock": Power.LOCK_THREADS,
            "unlock": Power.LOCK_THREADS,
            "pin": Power.PIN_THREADS,
            "unpin": Power.PIN_THREADS,
            "soft_delete_thread": Power.DELETE_THREADS,
            "restore_thread": Power.DELETE_THREADS,
            "soft_delete_message": Power.DELETE_MESSAGES,
            "restore_message": Power.DELETE_MESSAGES,
        }.get(action)
        # No delegated edit-message power exists.
        return required is not None and moderator.has_permission(required)

    @classmethod
    def postable(cls, rows, user):
        """Whoever is signed in and can read a conversation writes in it, unless locked.

        A queued job can write for someone whose account was deactivated meanwhile.
        """
        if not getattr(user, "is_active", False):
            return rows.none()
        return cls.allowed(rows.filter(is_locked=False), user, PermissionTypes.READ)

    @classmethod
    def reached(cls, user, pks) -> set:
        """Those of ``pks`` that ``user`` can read, or could until they were deleted."""
        rows = Conversation.all_objects.filter(pk__in=pks)
        shown = cls.allowed(rows, user, PermissionTypes.READ)
        return set(shown.values_list("pk", flat=True))

    @classmethod
    def reaches(cls, user, conversation) -> bool:
        return bool(cls.reached(user, [conversation.pk]))

    @classmethod
    def moderation_history(cls, rows, user):
        """What was done in the threads of a corpus, for everybody who moderates there.

        That is less than the policy shows, so only the walls are asked besides.
        """
        rows = rows.filter(
            scope_fence(
                user,
                corpus="conversation__chat_with_corpus",
                document="conversation__chat_with_document",
                conversation="conversation",
            ),
            fence(rows.model, user),
        )
        if site_admin(user):
            return rows
        appointed = CorpusModerator.objects.filter(user=user).values("corpus_id")
        return rows.filter(
            Q(conversation__chat_with_corpus__creator=user)
            | Q(conversation__chat_with_corpus__in=appointed),
            conversation__conversation_type=ConversationTypeChoices.THREAD,
        )


also_decides(
    "conversations.Conversation",
    "write in it",
    "conversations/services/moderation_rules.py::postable",
    lambda user, thread: ModerationRules.postable(
        Conversation.objects.filter(pk=thread.pk), user
    ).exists(),
)
also_decides(
    "conversations.Conversation",
    "moderate it",
    "conversations/services/moderation_rules.py::can_moderate",
    lambda user, thread: ModerationRules.can_moderate(thread, user),
)
for _model in ("conversations.Conversation", "conversations.ChatMessage"):
    also_decides(
        _model,
        "delete it",
        "conversations/services/moderation_rules.py::can_remove",
        ModerationRules.can_remove,
    )
also_decides(
    "conversations.ChatMessage",
    "edit it",
    "conversations/services/moderation_rules.py::can_edit_message",
    ModerationRules.can_edit_message,
)
