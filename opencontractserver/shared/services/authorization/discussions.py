"""Owners moderate their own discussions. Delegates need the matching power."""

from django.contrib.auth import get_user_model
from django.db.models import Q

from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.conversations.models import ConversationTypeChoices as Kind
from opencontractserver.conversations.models import CorpusModerator
from opencontractserver.conversations.models import ModeratorPermissionChoices as Power
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.shared.user_can_mixin import is_deactivated
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .roles import is_creator, site_admin
from .standard import (
    authorized,
    grant_ids,
    granted_to_groups,
    holds,
    readable,
    readable_rows,
    readers_among,
)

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


def _open_matter(user) -> Q:
    """Conversations about a corpus and a document that ``user`` can read, or one of them.

    One that was about a corpus as well stays closed to a creator who had lost that.
    """
    corpus = Q(chat_with_corpus__in=readable_rows(Corpus, user))
    document = Q(chat_with_document__in=readable_rows(Document, user))
    return (
        (corpus & Q(chat_with_document__isnull=True))
        | (document & Q(chat_with_corpus__isnull=True))
        | (corpus & document)
    ) & ~Q(creator_id=getattr(user, "pk", None), closed_to_creator=True)


def _without_matter() -> Q:
    """What it was about is deleted, and was open to the creator until then."""
    return Q(
        chat_with_corpus__isnull=True,
        chat_with_document__isnull=True,
        closed_to_creator=False,
    )


def lost_threads(user) -> set[int]:
    """IDs of the threads ``user`` started about a matter that is closed to them now.

    Deleted threads are among them. A request looks them up once.
    """
    memo = request_memo("threads about lost matters")
    if user.pk not in memo:
        started = Conversation.all_objects.filter(
            creator=user, conversation_type=Kind.THREAD
        )
        kept = started.filter(_open_matter(user) | _without_matter())
        lost = started.exclude(pk__in=kept.values("pk"))
        memo[user.pk] = set(lost.values_list("pk", flat=True))
    return memo[user.pk]


def _started(conversation, user) -> bool:
    """Whoever started a thread has a say in it as long as its matter is open to them."""
    return is_creator(user, conversation) and conversation.pk not in lost_threads(user)


def can_change_conversation(user, conversation, action):
    """Any action but READ. Authorship counts as in ``_started``."""
    if is_creator(user, conversation) and not _started(conversation, user):
        return False
    return holds(user, conversation, action)


def changeable_conversations(rows, user, action):
    """``can_change_conversation`` for many of them, as a query."""
    rows = rows.filter(authorized(Conversation, user, action))
    if not user.is_authenticated:
        return rows
    return rows.exclude(creator=user, pk__in=lost_threads(user))


# What the methods of moderation do to a thread, and to a message in it.
_CHANGES_THREAD = {
    "lock": P.UPDATE,
    "unlock": P.UPDATE,
    "pin": P.UPDATE,
    "unpin": P.UPDATE,
    "restore_thread": P.UPDATE,
    "soft_delete_thread": P.DELETE,
}
_CHANGES_MESSAGE = {
    "edit_message": P.UPDATE,
    "restore_message": P.UPDATE,
    "soft_delete_message": P.DELETE,
}


def changed_by(action: str) -> P:
    """What ``action`` does to the thread or message, for ``refused``."""
    return {**_CHANGES_THREAD, **_CHANGES_MESSAGE}[action]


def _has_to_stay(user, conversation, action: str | None, message) -> bool:
    """Whether a wall, such as a legal hold, stops what ``action`` does to the row."""
    if action in _CHANGES_THREAD:
        return ethical_walls.walled(user, conversation, _CHANGES_THREAD[action])
    if action in _CHANGES_MESSAGE and message is not None:
        return ethical_walls.walled(user, message, _CHANGES_MESSAGE[action])
    return False


def can_moderate(conversation, user, action: str | None = None, message=None) -> bool:
    """Whoever started a conversation moderates it, and so do those over its context.

    ``message`` is the one that ``action`` is about, if it is about one.
    """
    if not getattr(user, "is_authenticated", False) or is_deactivated(user):
        return False
    if walled_off(user, conversation):
        return False
    if _has_to_stay(user, conversation, action, message):
        return False
    return _started(conversation, user) or _moderates_context(
        conversation, user, action
    )


def can_edit_message(user, message) -> bool:
    """Editing takes part in the conversation, so it needs READ on that.

    An author who can no longer read a thread keeps their message, but cannot change what
    the remaining participants see. After that it takes rights on the message itself, or
    the power to moderate the thread.
    """
    conversation = message.conversation
    if walled_off(user, conversation) or is_deactivated(user):
        return False
    if _has_to_stay(user, conversation, "edit_message", message):
        return False
    if not (site_admin(user) or conversation.user_can(user, P.READ)):
        return False
    # Nobody reads a deleted message, so its author is recognized here.
    return (
        is_creator(user, message)
        or message.user_can(user, P.CRUD)
        or can_moderate(conversation, user, "edit_message", message)
    )


def can_remove(user, row) -> bool:
    """Delete a conversation or a message that ``user`` can read: by DELETE on it, or by
    moderating the thread."""
    if isinstance(row, Conversation):
        conversation, action, message = row, "soft_delete_thread", None
    else:
        conversation, action, message = row.conversation, "soft_delete_message", row
    return row.user_can(user, P.DELETE) or can_moderate(
        conversation, user, action, message
    )


def can_undo(action, conversation, user, method: str) -> bool:
    """Whether ``user`` may take back a moderation ``action`` in ``conversation``.

    It takes the power to run ``method``, its inverse. Having started the thread is
    not enough to bring back a message of one's own that someone else removed.
    """
    message = action.message
    if not can_moderate(conversation, user, method, message):
        return False
    return (
        message is None
        or not is_creator(user, message)
        or action.moderator_id == user.pk
        or _moderates_context(conversation, user, method)
    )


def _moderates_context(conversation, user, action: str | None) -> bool:
    """Threads are moderated by their context's owners. A chat has no moderators."""
    if site_admin(user):
        return True
    if conversation.conversation_type != Kind.THREAD:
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


def readers(conversation, user_ids):
    """The active users among ``user_ids`` who can read ``conversation`` now.

    ``conversations`` the other way around, for one of them and many people. The number
    of queries does not depend on how many they are.
    """
    if conversation.deleted_at is not None:
        return []
    people = get_user_model().objects.filter(pk__in=user_ids, is_active=True)
    matters = [
        matter
        for matter in (conversation.chat_with_corpus, conversation.chat_with_document)
        if matter is not None
    ]
    for matter in matters:
        people = people.exclude(ethical_walls.walled_people(matter))
    direct = readers_among(people, conversation)
    if conversation.conversation_type != Kind.THREAD:
        return list(direct)
    # What a thread is about opens it. Having started it does so along with that.
    through_matter = people.exclude(ethical_walls.walled_people(conversation))
    for matter in matters:
        through_matter = readers_among(through_matter, matter)
    starter = Q(pk=conversation.creator_id)
    if conversation.closed_to_creator:
        through_matter = through_matter.exclude(starter)
    if conversation.is_public or not (matters or conversation.closed_to_creator):
        own = direct
    else:
        own = direct.filter(~starter | granted_to_groups(conversation, people))
    found = {user.pk: user for user in own}
    if matters:
        found |= {user.pk: user for user in through_matter}
    return list(found.values())


def conversations(rows, user):
    """Only threads inherit their matter. Chats require independent access.

    A thread belongs to its matter. Having started it opens it only along with that, so
    whoever loses the corpus also loses what others go on writing there.
    """
    direct = readable(rows.model, user)
    signed_in = getattr(user, "is_authenticated", False)
    own = direct
    if signed_in:
        # A direct grant to the creator does not count. It comes with starting a thread.
        own &= (
            ~Q(creator=user)
            | Q(is_public=True)
            | _without_matter()
            | Q(pk__in=grant_ids(rows.model, user, groups=True))
        )
    allowed = Q(conversation_type=Kind.THREAD) & (own | _open_matter(user))
    if signed_in:
        allowed |= Q(conversation_type=Kind.CHAT) & direct
    # A conversation about a walled-off matter goes with it, own or not.
    fence = ethical_walls.fence(rows.model, user)
    fence &= ethical_walls.scope_fence(user, **_ABOUT)
    return rows.filter(allowed, fence).order_by("-created")


def reached(user, pks) -> set:
    """Those of ``pks`` that ``user`` can read, or could until they were deleted."""
    rows = Conversation.all_objects.filter(pk__in=pks)
    return set(conversations(rows, user).values_list("pk", flat=True))


def reaches(user, conversation) -> bool:
    return bool(reached(user, [conversation.pk]))


def postable(rows, user):
    """Whoever is signed in and can read a conversation writes in it, unless locked.

    A queued job can write for someone whose account was deactivated meanwhile.
    """
    if not getattr(user, "is_active", False):
        return rows.none()
    return conversations(rows.filter(is_locked=False), user)


def messages(rows, user):
    """A private chat never inherits READ from its document or corpus."""
    allowed = Q(conversation__in=Conversation.objects.visible_to_user(user))
    if getattr(user, "is_authenticated", False):
        own = (
            Q(creator=user)
            | Q(pk__in=grant_ids(rows.model, user, action=P.READ))
            | Q(pk__in=grant_ids(rows.model, user, groups=True, action=P.READ))
        )
        allowed |= own & ethical_walls.scope_fence(user, **_MESSAGE_ABOUT)
    return rows.filter(allowed, deleted_at__isnull=True).order_by("created")


def open_to_every_reader(corpus):
    """The threads about ``corpus``, and the messages in them, that nobody who reads the
    corpus is kept from. For numbers that all of its readers are shown alike.

    ``conversations`` and ``messages`` decide for one person. A thread that is about a
    document as well takes READ on that, which the corpus does not give.
    """

    def closed(model):
        return ethical_walls.closed_to_some_readers(corpus, model)

    documents = Document._base_manager.filter(closed(Document))
    threads = Conversation.objects.filter(
        Q(is_public=True)
        | Q(chat_with_document__isnull=True)
        | Q(chat_with_document__is_public=True),
        ~closed(Conversation),
        chat_with_corpus=corpus,
        conversation_type=Kind.THREAD,
        deleted_at__isnull=True,
    ).exclude(chat_with_document__in=documents)
    messages = ChatMessage.objects.filter(
        ~closed(ChatMessage), conversation__in=threads, deleted_at__isnull=True
    )
    return threads, messages


def moderators(rows, user):
    """The owner of a corpus sees who moderates it. Others see their own appointment."""
    if not getattr(user, "is_authenticated", False):
        return rows.none()
    return rows.filter(
        Q(corpus__creator=user) | Q(user=user),
        ethical_walls.scope_fence(user, corpus="corpus"),
    )


def _appointed_to(user):
    return CorpusModerator.objects.filter(user=user).values("corpus_id")


def moderation_actions(rows, user):
    """Read by whoever moderates the conversation, for everything done in it.

    Site administrators also read those whose conversation is gone.
    """
    if not getattr(user, "is_authenticated", False):
        return rows.none()
    rows = rows.filter(ethical_walls.scope_fence(user, **_MESSAGE_ABOUT))
    if site_admin(user):
        return rows
    return rows.filter(
        Q(conversation__creator=user) & ~Q(conversation__in=lost_threads(user))
        | Q(conversation__conversation_type=Kind.THREAD)
        & (
            Q(conversation__chat_with_corpus__creator=user)
            | Q(conversation__chat_with_document__creator=user)
            | Q(conversation__chat_with_corpus__in=_appointed_to(user))
        )
    )


def moderation_history(rows, user):
    """The corpus history covers its threads, for every assigned moderator."""
    rows = rows.filter(
        ethical_walls.scope_fence(user, **_MESSAGE_ABOUT),
        ethical_walls.fence(rows.model, user),
    )
    if site_admin(user):
        return rows
    return rows.filter(
        Q(conversation__chat_with_corpus__creator=user)
        | Q(conversation__chat_with_corpus__in=_appointed_to(user)),
        conversation__conversation_type=Kind.THREAD,
    )
