"""Owners moderate their own discussions. Delegates need the matching power."""

from . import ethical_walls


def can_moderate(conversation, user, action: str | None = None) -> bool:
    """Threads are moderated by their context's owners. A chat has no moderators."""
    from opencontractserver.conversations.models import (
        ConversationTypeChoices,
        CorpusModerator,
    )
    from opencontractserver.conversations.models import (
        ModeratorPermissionChoices as Power,
    )

    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser or conversation.creator_id == user.pk:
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

    from opencontractserver.types.enums import PermissionTypes as P

    users = get_user_model().objects.filter(pk__in=user_ids, is_active=True)
    if conversation.user_can(AnonymousUser(), P.READ):
        return list(users)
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
    document = Q(
        chat_with_document__in=Document.objects.filter(readable(Document, user))
    )
    context = (
        (corpus & Q(chat_with_document__isnull=True))
        | (document & Q(chat_with_corpus__isnull=True))
        | (corpus & document)
    )
    allowed = Q(conversation_type=Kind.THREAD) & (direct | context)
    if getattr(user, "is_authenticated", False):
        allowed |= Q(conversation_type=Kind.CHAT) & direct
    # A conversation about a walled-off matter goes with it, own or not.
    allowed = ethical_walls.scoped(
        allowed, user, corpus="chat_with_corpus", document="chat_with_document"
    )
    return rows.filter(allowed).order_by("-created")


def messages(rows, user):
    """A private chat never inherits READ from its document or corpus."""
    from django.db.models import Q

    from opencontractserver.conversations.models import Conversation
    from opencontractserver.types.enums import PermissionTypes as P

    from .standard import grant_ids

    allowed = Q(conversation__in=Conversation.objects.visible_to_user(user))
    if getattr(user, "is_authenticated", False):
        own = (
            Q(creator=user)
            | Q(pk__in=grant_ids(rows.model, user, action=P.READ))
            | Q(pk__in=grant_ids(rows.model, user, groups=True, action=P.READ))
        )
        allowed |= ethical_walls.scoped(
            own,
            user,
            corpus="conversation__chat_with_corpus",
            document="conversation__chat_with_document",
        )
    return rows.filter(allowed, deleted_at__isnull=True).order_by("created")


def moderation_history(rows, user):
    """The corpus history covers its threads, for every assigned moderator."""
    from django.db.models import Q

    from opencontractserver.conversations.models import ConversationTypeChoices

    from .roles import site_admin

    if site_admin(user):
        return rows
    return rows.filter(
        Q(conversation__chat_with_corpus__creator=user)
        | Q(conversation__chat_with_corpus__moderators__user=user),
        conversation__conversation_type=ConversationTypeChoices.THREAD,
    ).distinct()


def can_read_action(action, user):
    """Individual actions use thread moderation rights. Orphans are admin-only."""
    from .roles import site_admin

    return site_admin(user) or bool(
        action.conversation and can_moderate(action.conversation, user)
    )
