"""
Signal handlers for the conversations app.

Handles automatic updates of denormalized vote counts and user reputation
when votes are created, updated, or deleted. Keeps threads closed to creators who had
lost the corpus or document when it is deleted. Records who moderates a corpus in the
audit trail.
"""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from opencontractserver.conversations.models import (
    ConversationVote,
    CorpusModerator,
    MessageVote,
    UserReputation,
    VoteType,
)
from opencontractserver.shared.access_events import record_moderator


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
def update_message_vote_counts(instance, **kwargs):
    recalculate_vote_counts(instance.message)


@receiver(post_save, sender=ConversationVote)
@receiver(post_delete, sender=ConversationVote)
def update_thread_vote_counts(instance, **kwargs):
    recalculate_vote_counts(instance.conversation)


def recalculate_vote_counts(subject):
    """Count the votes on a message or a thread again, and store the counts on it.

    From scratch, so that a count that was wrong is right after the next vote. Of two
    people who vote at once, the second waits here until the vote of the first is there
    to be counted.
    """
    from django.db.models import Count, Q

    with transaction.atomic():
        rows = type(subject)._base_manager.select_for_update(no_key=True)
        rows.filter(pk=subject.pk).first()
        vote_counts = subject.votes.aggregate(
            upvotes=Count("id", filter=Q(vote_type=VoteType.UPVOTE)),
            downvotes=Count("id", filter=Q(vote_type=VoteType.DOWNVOTE)),
        )
        subject.upvote_count = vote_counts["upvotes"]
        subject.downvote_count = vote_counts["downvotes"]
        subject.save(update_fields=["upvote_count", "downvote_count"])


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
    from django.db.models import Count, Q

    from opencontractserver.conversations.models import ChatMessage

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
