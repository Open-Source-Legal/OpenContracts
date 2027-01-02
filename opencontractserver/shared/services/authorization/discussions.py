"""Who reads conversations and messages, and who moderates a corpus.

Who writes in a conversation and moderates it is in
``conversations/services/moderation_rules.py``.
"""

from django.contrib.auth import get_user_model
from django.db.models import Q

from opencontractserver.conversations.models import ChatMessage, Conversation
from opencontractserver.conversations.models import ConversationTypeChoices as Kind
from opencontractserver.conversations.models import CorpusModerator
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.shared.request_memo import request_memo
from opencontractserver.types.enums import PermissionTypes as P

from . import ethical_walls
from .roles import site_admin
from .rules import AUTHOR, OWN_RIGHTS, Rule
from .standard import (
    by_own_rights,
    grant_ids,
    granted_to_groups,
    readers_among,
    rows_by_own_rights,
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
    corpus = Q(chat_with_corpus__in=rows_by_own_rights(Corpus, user))
    document = Q(chat_with_document__in=rows_by_own_rights(Document, user))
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


class _Lost(Rule):
    """A thread in ``lost_threads``."""

    def where(self, model, user, action):
        return Q(pk__in=lost_threads(user) if user.is_authenticated else ())

    def allows(self, user, row, action):
        return user.is_authenticated and row.pk in lost_threads(user)

    def facts(self):
        return frozenset({"pk"})


# Authorship counts as in ``_started``.
CHANGES = OWN_RIGHTS & ~(AUTHOR & _Lost())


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
    direct = by_own_rights(rows.model, user)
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
