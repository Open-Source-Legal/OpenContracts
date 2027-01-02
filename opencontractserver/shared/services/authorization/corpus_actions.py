"""Who reads and deletes a corpus action, and what one unattended agent run may reach.

Who may set one up and run it is in ``corpuses/services/action_rules.py``.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.db.models import Q

from opencontractserver.annotations.models import Annotation, Note
from opencontractserver.constants.tools import (
    ACTOR_SCOPED_TOOLS,
    CORPUS_CREATING_TOOLS,
)
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
    ConversationTypeChoices,
)
from opencontractserver.corpuses.models import Corpus
from opencontractserver.documents.models import Document
from opencontractserver.types.enums import PermissionTypes as P

from .corpuses import active_paths
from .ethical_walls import fence
from .retrieval import retrievable
from .rules import ADMINISTRATOR, OWN_RIGHTS, EachOf, For, Via, Where
from .sources import source_visible
from .standard import by_own_rights, rows_by_own_rights


def _by_own_rights(model, user):
    """READ on the action itself and on its corpus."""
    return by_own_rights(model, user) & Q(corpus__in=rows_by_own_rights(Corpus, user))


# Deleting an action takes UPDATE on the corpus, whoever set it up. One that runs on all
# corpuses is for site administrators.
_DELETED = (Where("run_on_all_corpuses", False) | ADMINISTRATOR) & Via(
    "corpus", P.UPDATE
)

CHANGES = EachOf(For([P.DELETE], _DELETED, OWN_RIGHTS))


def actions_shown(rows, user):
    """By rights of their own and READ on the corpus, and to whoever may delete them."""
    deletable = _DELETED.where(rows.model, user, P.DELETE)
    return rows.filter(
        _by_own_rights(rows.model, user) | (deletable & fence(rows.model, user))
    )


@dataclass(frozen=True)
class RunScope:
    """What one unattended agent run may reach.

    The run acts as ``actor_id``, whose event triggered it, on instructions
    written by ``installer_id``, and its answer is shown to everyone who can
    read the corpus. So it stays inside that corpus, and leaves out results of
    a private analysis or extract unless both of them can read it.
    ``thread_id`` is the discussion that triggered it, if any, and
    ``agent_config_id`` the agent it posts as.
    """

    corpus_id: int
    installer_id: int
    actor_id: int
    thread_id: int | None = None
    agent_config_id: int | None = None

    @property
    def installer(self):
        """The person whose instructions the run follows."""
        return get_user_model().objects.get(pk=self.installer_id)

    @property
    def is_installers_own(self) -> bool:
        """Whether whoever triggered the run also set up its action."""
        return self.actor_id == self.installer_id

    def allows_tool(self, name: str) -> bool:
        if name in CORPUS_CREATING_TOOLS:
            return False
        return self.is_installers_own or name not in ACTOR_SCOPED_TOOLS

    def _rows(self, model):
        documents = active_paths(self.corpus_id).values("document_id")
        # A thread about a document has a narrower audience than its corpus.
        threads = Conversation.objects.filter(
            Q(chat_with_document__isnull=True) | Q(pk=self.thread_id),
            chat_with_corpus_id=self.corpus_id,
            conversation_type=ConversationTypeChoices.THREAD,
        )
        if model is Corpus:
            return Corpus.objects.filter(pk=self.corpus_id)
        if model is Document:
            return Document.objects.filter(pk__in=documents)
        if model is Conversation:
            return threads
        if model is ChatMessage:
            return ChatMessage.objects.filter(conversation__in=threads)
        if model is Note:
            return Note.objects.filter(corpus_id=self.corpus_id, document__in=documents)
        if model is Annotation:
            # Only a private source needs the installer's READ. The admin behind
            # an installation-wide action may have none on the corpus itself.
            actor = get_user_model().objects.get(pk=self.actor_id)
            rows = retrievable(Annotation, actor, corpus_id=self.corpus_id)
            return rows.filter(source_visible(self.installer))
        return model.objects.none()

    def _found(self, model, ids: Iterable[int]) -> set[int]:
        return set(self._rows(model).filter(pk__in=ids).values_list("pk", flat=True))

    def covers(self, model, ids: Iterable[int]) -> bool:
        """Whether every row named in ``ids`` is inside the run's scope."""
        wanted = set(ids)
        return self._found(model, wanted) == wanted

    def filter_hits(self, hits: list[dict]) -> list[dict]:
        """Drop the annotation hits outside the scope. A search asks the actor only."""
        found = self._found(Annotation, [hit["annotation_id"] for hit in hits])
        return [hit for hit in hits if hit["annotation_id"] in found]
