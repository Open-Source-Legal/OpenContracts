"""Owners moderate their own discussions. Delegates need the matching power."""

from opencontractserver.shared.user_can_mixin import is_deactivated
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .roles import site_admin

# Lookups to the matter a conversation is about, from it and from its messages.
_ABOUT = {"corpus": "chat_with_corpus", "document": "chat_with_document"}
_MESSAGE_ABOUT = {
    "conversation": "conversation",
    **{kind: f"conversation__{path}" for kind, path in _ABOUT.items()},
}


def walled_off(user, conversation) -> bool:
    """An ethical wall stands between ``user`` and this, or what it is about."""
    return ethical_walls.walled(
        user, conversation, P.READ
    ) or ethical_walls.scope_walled(user, conversation, **_ABOUT)


def can_moderate(conversation, user, action: str | None = None) -> bool:
    """Whoever started a conversation moderates it, and so do those over its context."""
    if not getattr(user, "is_authenticated", False) or is_deactivated(user):
        return False
    if walled_off(user, conversation):
        return False
    return conversation.creator_id == user.pk or _moderates_context(
        conversation, user, action
    )


def can_undo(action, conversation, user, method: str) -> bool:
    """Whether ``user`` may take back a moderation ``action`` in ``conversation``.

    It takes the power to run ``method``, its inverse. Having started the thread is
    not enough to bring back a message of one's own that someone else removed.
    """
    message = action.message
    if not can_moderate(conversation, user, method):
        return False
    return (
        message is None
        or message.creator_id != user.pk
        or action.moderator_id == user.pk
        or _moderates_context(conversation, user, method)
    )


def _moderates_context(conversation, user, action: str | None) -> bool:
    """Threads are moderated by their context's owners. A chat has no moderators."""
    from opencontractserver.conversations.models import (
        ConversationTypeChoices,
        CorpusModerator,
    )
    from opencontractserver.conversations.models import (
        ModeratorPermissionChoices as Power,
    )

    if site_admin(user):
        return True
    if conversation.conversation_type != ConversationTypeChoices.THREAD:
        # Owning the corpus or document a chat is about gives no say over it.
        return False
    corpus = conversation.chat_with_corpus
    if corpus and corpus.creator_id == user.pk:
        return True
    document = conversation.chat_with_document
    if document and document.creator_id == user.pk:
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


def readers(conversation, user_ids):
    """The active users among ``user_ids`` who can read ``conversation`` now."""
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import AnonymousUser

    users = get_user_model().objects.filter(pk__in=user_ids, is_active=True)
    if conversation.user_can(AnonymousUser(), P.READ):
        # What a visitor may read every account may, unless a wall names it.
        return [user for user in users if not walled_off(user, conversation)]
    return [user for user in users if conversation.user_can(user, P.READ)]


def conversations(rows, user):
    """Only threads inherit their context. Chats require independent access."""
    from django.db.models import Q

    from opencontractserver.conversations.models import ConversationTypeChoices as Kind
    from opencontractserver.corpuses.models import Corpus
    from opencontractserver.documents.models import Document

    from .standard import readable, readable_rows

    direct = readable(rows.model, user)
    corpus = Q(chat_with_corpus__in=readable_rows(Corpus, user))
    document = Q(chat_with_document__in=readable_rows(Document, user))
    context = (
        (corpus & Q(chat_with_document__isnull=True))
        | (document & Q(chat_with_corpus__isnull=True))
        | (corpus & document)
    )
    allowed = Q(conversation_type=Kind.THREAD) & (direct | context)
    if getattr(user, "is_authenticated", False):
        allowed |= Q(conversation_type=Kind.CHAT) & direct
    # A conversation about a walled-off matter goes with it, own or not.
    fence = ethical_walls.fence(rows.model, user)
    fence &= ethical_walls.scope_fence(user, **_ABOUT)
    return rows.filter(allowed, fence).order_by("-created")


def postable(rows, user):
    """Whoever is signed in and can read a conversation writes in it, unless locked.

    A queued job can write for someone whose account was deactivated meanwhile.
    """
    if not getattr(user, "is_active", False):
        return rows.none()
    return conversations(rows.filter(is_locked=False), user)


def messages(rows, user):
    """A private chat never inherits READ from its document or corpus."""
    from django.db.models import Q

    from opencontractserver.conversations.models import Conversation

    from .standard import grant_ids

    allowed = Q(conversation__in=Conversation.objects.visible_to_user(user))
    if getattr(user, "is_authenticated", False):
        own = (
            Q(creator=user)
            | Q(pk__in=grant_ids(rows.model, user, action=P.READ))
            | Q(pk__in=grant_ids(rows.model, user, groups=True, action=P.READ))
        )
        allowed |= own & ethical_walls.scope_fence(user, **_MESSAGE_ABOUT)
    return rows.filter(allowed, deleted_at__isnull=True).order_by("created")


def moderators(rows, user):
    """The owner of a corpus sees who moderates it. Others see their own appointment."""
    from django.db.models import Q

    if not getattr(user, "is_authenticated", False):
        return rows.none()
    return rows.filter(
        Q(corpus__creator=user) | Q(user=user),
        ethical_walls.scope_fence(user, corpus="corpus"),
    )


def _appointed_to(user):
    from opencontractserver.conversations.models import CorpusModerator

    return CorpusModerator.objects.filter(user=user).values("corpus_id")


def moderation_actions(rows, user):
    """Read by whoever moderates the conversation, for everything done in it.

    Site administrators also read those whose conversation is gone.
    """
    from django.db.models import Q

    from opencontractserver.conversations.models import ConversationTypeChoices

    if not getattr(user, "is_authenticated", False):
        return rows.none()
    rows = rows.filter(ethical_walls.scope_fence(user, **_MESSAGE_ABOUT))
    if site_admin(user):
        return rows
    return rows.filter(
        Q(conversation__creator=user)
        | Q(conversation__conversation_type=ConversationTypeChoices.THREAD)
        & (
            Q(conversation__chat_with_corpus__creator=user)
            | Q(conversation__chat_with_document__creator=user)
            | Q(conversation__chat_with_corpus__in=_appointed_to(user))
        )
    )


def moderation_history(rows, user):
    """The corpus history covers its threads, for every assigned moderator."""
    from django.db.models import Q

    from opencontractserver.conversations.models import ConversationTypeChoices

    rows = rows.filter(ethical_walls.scope_fence(user, **_MESSAGE_ABOUT))
    if site_admin(user):
        return rows
    return rows.filter(
        Q(conversation__chat_with_corpus__creator=user)
        | Q(conversation__chat_with_corpus__in=_appointed_to(user)),
        conversation__conversation_type=ConversationTypeChoices.THREAD,
    )
