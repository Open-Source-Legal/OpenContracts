"""
Signal handlers for the conversations app.

Handles automatic updates of denormalized vote counts (messages and threads) and user
reputation (messages) when votes are created, updated, or deleted. Keeps threads closed
to creators who had lost the corpus or document when it is deleted. Records who moderates
a corpus in the audit trail.
"""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationVote,
    CorpusModerator,
    MessageVote,
    UserReputation,
    VoteType,
)
from opencontractserver.shared.access_events import record_moderator
from opencontractserver.shared.db_utils import hold_row


def _stored(appointment):
    rows = CorpusModerator._base_manager.select_related("user", "corpus")
    return rows.filter(pk=appointment.pk).first()


@receiver(pre_save, sender=CorpusModerator)
def remember_appointment(instance, raw, **kwargs):
    if not raw:
        instance._before = _stored(instance)


@receiver(post_save, sender=CorpusModerator)
def record_appointment(instance, raw, **kwargs):
    """What the database holds, because ``update_fields`` can leave something out."""
    if raw:
        return
    before, now = instance._before, _stored(instance)
    if before and (before.user_id, before.corpus_id) != (now.user_id, now.corpus_id):
        record_moderator(before, removed=True)
        before = None
    if before is None or before.permissions != now.permissions:
        record_moderator(now)


@receiver(post_delete, sender=CorpusModerator)
def record_dismissal(instance, origin, **kwargs):
    """``origin`` is what the deletion started from: a row or a queryset. If the person or
    the corpus goes, nobody took the appointment away, and an entry could not point at them
    any more. If only the account goes that made the appointment, the person loses it.
    """
    model = getattr(origin, "model", type(origin))
    if model is CorpusModerator:
        record_moderator(instance, removed=True)
    elif model is get_user_model():
        accounts = [origin] if isinstance(origin, model) else origin
        leaving = {each.pk for each in accounts}
        if leaving.isdisjoint({instance.user_id, instance.corpus.creator_id}):
            record_moderator(instance, removed=True, leaving=leaving)


@receiver(pre_delete, sender="corpuses.Corpus")
@receiver(pre_delete, sender="documents.Document")
def keep_threads_closed(sender, instance, **kwargs):
    from opencontractserver.conversations.services import ConversationService

    ConversationService.keep_closed(instance)


@receiver(post_save, sender=MessageVote)
@receiver(post_delete, sender=MessageVote)
def count_votes_on_message(instance, **kwargs):
    recalculate_vote_counts(ChatMessage, instance.message_id)


@receiver(post_save, sender=ConversationVote)
@receiver(post_delete, sender=ConversationVote)
def count_votes_on_thread(instance, **kwargs):
    recalculate_vote_counts(Conversation, instance.conversation_id)


def recalculate_vote_counts(model, pk):
    """Count the votes on a message or a thread again, and store the numbers.

    From scratch, so that a wrong number is right after the next vote. Two votes at the
    same time wait for each other, or neither would count the other one. With ``update``,
    because a vote is no edit of what it is about (``modified``), and because there may be
    no such row any more: deleting one deletes its votes.
    """
    rows = model._base_manager.filter(pk=pk)
    with transaction.atomic():
        hold_row(rows)
        rows.update(
            **rows.aggregate(
                upvote_count=Count("votes", filter=Q(votes__vote_type=VoteType.UPVOTE)),
                downvote_count=Count(
                    "votes", filter=Q(votes__vote_type=VoteType.DOWNVOTE)
                ),
            )
        )


@receiver(post_save, sender=MessageVote)
def update_reputation_on_vote_change(sender, instance, created, **kwargs):
    """
    Trigger reputation recalculation when a vote is created or changed.
    This can be made asynchronous with Celery for better performance.
    """
    message = instance.message
    message_author = message.creator

    # Update global reputation
    update_user_reputation(message_author, corpus=None)

    # Update corpus-specific reputation if message is in a corpus
    if message.conversation.chat_with_corpus:
        update_user_reputation(message_author, message.conversation.chat_with_corpus)


@receiver(post_delete, sender=MessageVote)
def update_reputation_on_vote_delete(sender, instance, **kwargs):
    """
    Trigger reputation recalculation when a vote is deleted.
    """
    message = instance.message
    message_author = message.creator

    # Update global reputation
    update_user_reputation(message_author, corpus=None)

    # Update corpus-specific reputation if message is in a corpus
    if message.conversation.chat_with_corpus:
        update_user_reputation(message_author, message.conversation.chat_with_corpus)


def update_user_reputation(user, corpus=None):
    """
    Calculate and update user reputation based on votes received.

    Args:
        user: The user whose reputation to update
        corpus: The corpus to calculate reputation for (None = global)
    """
    # Get all messages by this user in the relevant scope
    messages_query = ChatMessage.objects.filter(creator=user)

    if corpus:
        messages_query = messages_query.filter(conversation__chat_with_corpus=corpus)

    # Calculate vote counts across all user's messages
    vote_stats = messages_query.aggregate(
        total_upvotes=Count(
            "votes",
            filter=Q(votes__vote_type=VoteType.UPVOTE),
        ),
        total_downvotes=Count(
            "votes",
            filter=Q(votes__vote_type=VoteType.DOWNVOTE),
        ),
    )

    total_upvotes = vote_stats["total_upvotes"] or 0
    total_downvotes = vote_stats["total_downvotes"] or 0
    reputation_score = total_upvotes - total_downvotes

    # Create or update reputation record
    reputation, created = UserReputation.objects.update_or_create(
        user=user,
        corpus=corpus,
        defaults={
            "reputation_score": reputation_score,
            "total_upvotes_received": total_upvotes,
            "total_downvotes_received": total_downvotes,
            "creator": user,  # Set creator for BaseOCModel
        },
    )

    return reputation
