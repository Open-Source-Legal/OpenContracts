"""Votes on messages and threads.

Whoever can read a message or a thread votes on it, except for its author. Each person has
one vote, which they can change or take back. ``corpuses/services/votes.py`` has the votes
on a corpus.
"""

from typing import TYPE_CHECKING, Any, NamedTuple, Union

from opencontractserver.shared.services import BaseService, ServiceResult
from opencontractserver.shared.services.authorization.roles import is_creator
from opencontractserver.types.enums import PermissionTypes
from opencontractserver.utils.permissioning import set_permissions_for_obj_to_user

if TYPE_CHECKING:
    from opencontractserver.conversations.models import ChatMessage, Conversation


class Vote(NamedTuple):
    """What somebody voted on, and how: before and now. ``None`` is no vote."""

    subject: Union["ChatMessage", "Conversation"]
    before: str | None
    now: str | None


class DiscussionVoteService(BaseService):
    INVALID = "Invalid vote_type. Must be 'upvote' or 'downvote'"
    MESSAGE_NOT_FOUND = "Message not found"
    THREAD_NOT_FOUND = (
        "Conversation not found or you do not have permission to access it"
    )

    @classmethod
    def vote_on_message(
        cls, user: Any, message_pk: Any, vote_type: str
    ) -> ServiceResult[Vote]:
        from opencontractserver.conversations.models import ChatMessage, MessageVote

        wanted = cls._vote_type(vote_type)
        if wanted is None:
            return ServiceResult.failure(cls.INVALID)
        message = cls.get_or_none(ChatMessage, message_pk, user)
        if message is None:
            return ServiceResult.failure(cls.MESSAGE_NOT_FOUND)
        if is_creator(user, message):
            return ServiceResult.failure("You cannot vote on your own messages")
        before = cls._cast(user, MessageVote, wanted, message=message)
        cls._read_counts(message)
        return ServiceResult.success(Vote(message, before, wanted))

    @classmethod
    def vote_on_thread(
        cls, user: Any, conversation_pk: Any, vote_type: str
    ) -> ServiceResult[Vote]:
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationVote,
        )

        wanted = cls._vote_type(vote_type)
        if wanted is None:
            return ServiceResult.failure(cls.INVALID)
        thread = cls.get_or_none(Conversation, conversation_pk, user)
        if thread is None:
            return ServiceResult.failure(cls.THREAD_NOT_FOUND)
        if is_creator(user, thread):
            return ServiceResult.failure("You cannot vote on your own threads")
        before = cls._cast(user, ConversationVote, wanted, conversation=thread)
        cls._read_counts(thread)
        return ServiceResult.success(Vote(thread, before, wanted))

    @classmethod
    def take_back_from_message(cls, user: Any, message_pk: Any) -> ServiceResult[Vote]:
        from opencontractserver.conversations.models import ChatMessage, MessageVote

        message = cls.get_or_none(ChatMessage, message_pk, user)
        if message is None:
            return ServiceResult.failure(cls.MESSAGE_NOT_FOUND)
        vote = MessageVote.objects.filter(message=message, creator=user).first()
        if vote is None:
            return ServiceResult.success(Vote(message, None, None))
        vote.delete()
        cls._read_counts(message)
        return ServiceResult.success(Vote(message, vote.vote_type, None))

    @classmethod
    def take_back_from_thread(
        cls, user: Any, conversation_pk: Any
    ) -> ServiceResult[Vote]:
        from opencontractserver.conversations.models import (
            Conversation,
            ConversationVote,
        )

        thread = cls.get_or_none(Conversation, conversation_pk, user)
        if thread is None:
            return ServiceResult.failure(cls.THREAD_NOT_FOUND)
        vote = ConversationVote.objects.filter(
            conversation=thread, creator=user
        ).first()
        if vote is None:
            return ServiceResult.success(Vote(thread, None, None))
        vote.delete()
        cls._read_counts(thread)
        return ServiceResult.success(Vote(thread, vote.vote_type, None))

    @staticmethod
    def _read_counts(subject: Union["ChatMessage", "Conversation"]) -> None:
        """A signal has counted the votes, but only in the database."""
        subject.refresh_from_db(fields=["upvote_count", "downvote_count"])

    @staticmethod
    def _vote_type(given: str) -> str | None:
        wanted = given.lower()
        return wanted if wanted in ("upvote", "downvote") else None

    @staticmethod
    def _cast(user: Any, vote_model: Any, wanted: str, **subject: Any) -> str | None:
        """Save the vote of ``user``, and say what it was before."""
        vote = vote_model.objects.filter(creator=user, **subject).first()
        if vote is None:
            vote = vote_model.objects.create(creator=user, vote_type=wanted, **subject)
            set_permissions_for_obj_to_user(
                user, vote, [PermissionTypes.CRUD], is_new=True
            )
            return None
        before = vote.vote_type
        if before != wanted:
            vote.vote_type = wanted
            vote.save(update_fields=["vote_type"])
        return before
