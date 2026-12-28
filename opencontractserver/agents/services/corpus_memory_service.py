"""``CorpusMemoryService`` — a person reading and editing corpus memories.

A corpus has a shared memory and one personal memory per user
(``opencontractserver/agents/memory.py``). This service holds who may see and
change each of them:

* **Shared**: anyone who can read the corpus reads it. Editing it takes corpus
  CRUD, the same right the ``suggest_memory_update`` tool asks for.
* **Personal**: only the user whose memory it is, while they can read the
  corpus. No argument names another user, so there is none to ask for.

The history of a memory shows text that was removed from it, so only people who
can edit a memory see its history.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opencontractserver.agents.memory import (
    memory_text,
    read_memory,
    split_frontmatter,
    write_memory,
)
from opencontractserver.constants.agent_memory import (
    MEMORY_HISTORY_LIMIT,
    MEMORY_MAX_LENGTH,
)
from opencontractserver.shared.services.authorization import log_denial
from opencontractserver.shared.services.base import BaseService
from opencontractserver.shared.services.conventions import ServiceResult
from opencontractserver.types.enums import PermissionTypes

if TYPE_CHECKING:
    from opencontractserver.agents.models import CorpusMemoryRevision
    from opencontractserver.corpuses.models import Corpus

logger = logging.getLogger(__name__)

NOT_EDITABLE = "Memory not found or you do not have permission to edit it."
TOO_LONG = f"A memory can hold at most {MEMORY_MAX_LENGTH:,} characters."
CHANGED_MEANWHILE = (
    "This memory changed while you were editing. Save again to replace the newer "
    "version with yours, or cancel to see it."
)
NOT_SAVED = "This memory could not be saved. Try again later."


class _ChangedMeanwhile(Exception):
    """The memory is not the one the person was looking at."""


@dataclass(frozen=True)
class CorpusMemory:
    """One memory, as the person asking for it may see it."""

    corpus: Corpus
    # Whose personal memory this is. ``None`` for the shared memory.
    owner_id: int | None
    content: str
    can_edit: bool

    @property
    def version(self) -> str:
        """Identifies the text, so an edit can say what it was based on."""
        return _version(self.content)


def _version(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


class CorpusMemoryService(BaseService):
    """Read, edit and audit the memories of a corpus."""

    @classmethod
    def can_edit_shared(cls, user: Any, corpus: Corpus, *, request: Any = None) -> bool:
        """Whether ``user`` may write what every agent on the corpus reads."""
        return cls.user_has(corpus, user, PermissionTypes.CRUD, request=request)

    @classmethod
    def get_memory(
        cls, user: Any, corpus_pk: Any, *, personal: bool, request: Any = None
    ) -> CorpusMemory | None:
        """The corpus's shared memory, or ``user``'s personal memory of it.

        ``None`` when the user cannot read the corpus, and for the personal
        memory of a visitor without an account.

        Raises:
            MemoryUnreadable: Storage failed to return the shared memory.
        """
        from opencontractserver.corpuses.models import Corpus

        corpus = cls.get_or_none(Corpus, corpus_pk, user, request=request)
        if corpus is None or (personal and not user.is_authenticated):
            return None
        owner_id = user.pk if personal else None
        return CorpusMemory(
            corpus=corpus,
            owner_id=owner_id,
            content=memory_text(read_memory(corpus, owner_id, strict=True)),
            can_edit=personal or cls.can_edit_shared(user, corpus, request=request),
        )

    @classmethod
    def edit_memory(
        cls,
        user: Any,
        corpus_pk: Any,
        *,
        personal: bool,
        content: str,
        base_version: str,
        request: Any = None,
    ) -> ServiceResult[CorpusMemory]:
        """Replace what a memory says. Empty ``content`` clears it.

        ``base_version`` is the ``version`` the person started from. The edit is
        refused if the memory has changed since, so nobody overwrites text they
        have not seen. Frontmatter is bookkeeping, not memory: the existing
        block is kept, and one pasted in with the text is dropped.
        """
        memory = cls.get_memory(user, corpus_pk, personal=personal, request=request)
        if memory is None:
            return ServiceResult.failure(NOT_EDITABLE)
        if not memory.can_edit:
            log_denial(user, memory.corpus, PermissionTypes.CRUD)
            return ServiceResult.failure(NOT_EDITABLE)
        # Before any other refusal, or the person would not learn of the change
        # and could overwrite it with their next try.
        if memory.version != base_version:
            return ServiceResult.failure(CHANGED_MEANWHILE)
        # Agents add to shared memory without this limit. One that is over it
        # can still be corrected, as long as it does not grow.
        if len(content) > max(MEMORY_MAX_LENGTH, len(memory.content)):
            return ServiceResult.failure(TOO_LONG)
        text = memory_text(content)

        def _replaced(current: str) -> str:
            if _version(memory_text(current)) != base_version:
                raise _ChangedMeanwhile
            return split_frontmatter(current)[0] + text

        try:
            write_memory(memory.corpus, _replaced, user, memory.owner_id)
        except _ChangedMeanwhile:
            return ServiceResult.failure(CHANGED_MEANWHILE)
        except OSError:
            # The error names the file on the server, which is not theirs to see.
            logger.exception("Could not save a memory of corpus %s", corpus_pk)
            return ServiceResult.failure(NOT_SAVED)
        cls.log_action("Edited memory of", memory.corpus, user, personal=personal)
        return ServiceResult.success(
            CorpusMemory(memory.corpus, memory.owner_id, text, can_edit=True)
        )

    @classmethod
    def list_history(
        cls, user: Any, corpus_pk: Any, *, personal: bool, request: Any = None
    ) -> list[CorpusMemoryRevision]:
        """The latest changes to a memory ``user`` can edit, newest first."""
        from opencontractserver.agents.models import CorpusMemoryRevision

        memory = cls.get_memory(user, corpus_pk, personal=personal, request=request)
        if memory is None or not memory.can_edit:
            return []
        revisions = CorpusMemoryRevision.objects.filter(corpus=memory.corpus)
        if memory.owner_id is None:
            revisions = revisions.filter(personal_memory__isnull=True)
        else:
            revisions = revisions.filter(personal_memory__user_id=memory.owner_id)
        return list(revisions.select_related("author")[:MEMORY_HISTORY_LIMIT])
